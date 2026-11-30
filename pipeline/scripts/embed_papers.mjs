#!/usr/bin/env node
/**
 * Embed staged papers (title + abstract, or title + keywords when there is no abstract) with the model in
 * pipeline/config/embedding.json, in two passes:
 *   1. every paper's own text into staging.paper_embeddings (deduplication compares these);
 *   2. the combined text of each kept paper that deduplication adds values to (paper_coalesced) into
 *      staging.paper_embeddings_coalesced. Everything after deduplication reads paper_embeddings_effective,
 *      which takes this vector where there is one.
 * A vector whose text and model are unchanged (text_hash) is kept, so a rerun only embeds what changed.
 *
 * Canonical HTML/LaTeX/boilerplate text cleaning is delegated to Python (`pipeline/core/text.py`)
 * so embedding, FTS5 indexing, classification, and topic modeling share one exact text representation.
 * Pending papers are sorted by text length before batching to minimize Transformer padding waste.
 *
 *   node pipeline/scripts/embed_papers.mjs [--limit N] [--threads N]
 *   STAGING_DB_PATH=... to point at another staging database.
 */
import { pipeline, env } from '@huggingface/transformers';
import Database from 'better-sqlite3';
import { execFileSync } from 'child_process';
import { createHash } from 'crypto';
import fs from 'fs';
import os from 'os';
import path from 'path';
import { fileURLToPath } from 'url';

function parsePositiveInt(raw, flag) {
  if (!raw || !/^\d+$/.test(raw)) throw new Error(`${flag} requires a positive integer`);
  const n = Number(raw);
  if (!Number.isSafeInteger(n) || n < 1) throw new Error(`${flag} requires a positive integer`);
  return n;
}

function parseArgs(argv) {
  let limit = Infinity;
  let threads;
  for (let i = 0; i < argv.length; i++) {
    const arg = argv[i];
    if (arg === '--limit') limit = parsePositiveInt(argv[++i], '--limit');
    else if (arg.startsWith('--limit=')) limit = parsePositiveInt(arg.slice('--limit='.length), '--limit');
    else if (arg === '--threads') threads = parsePositiveInt(argv[++i], '--threads');
    else if (arg.startsWith('--threads=')) threads = parsePositiveInt(arg.slice('--threads='.length), '--threads');
    else throw new Error(`Unknown argument: ${arg}`);
  }
  return { limit, threads };
}

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..', '..');
const cfg = JSON.parse(fs.readFileSync(path.join(ROOT, 'pipeline/config/embedding.json'), 'utf8'));
if (!/^[0-9a-f]{40}$/.test(cfg.revision ?? '')) throw new Error(`embedding.json: revision must be a full commit hash, got ${cfg.revision}`);
/** model@revision: stored with each vector, so a vector made by other weights is re-embedded, never trusted. */
const modelId = `${cfg.model}@${cfg.revision}`;
const BATCH = 32;

env.cacheDir = path.resolve(ROOT, cfg.cacheDir);
env.allowLocalModels = false;

const dbPath = process.env.STAGING_DB_PATH || path.join(ROOT, 'data/staging.db');

function resolvePython() {
  if (process.env.PYTHON) return process.env.PYTHON;
  const venvPy = path.join(ROOT, '.venv', 'bin', 'python3');
  return fs.existsSync(venvPy) ? venvPy : 'python3';
}

/**
 * Load canonical cleaned paper texts from `targetDbPath` via Python's `pipeline.core.text`: every paper's own text, or
 * with `coalesced` the combined texts of the kept papers deduplication adds values to.
 * Single source of truth for HTML decoding, LaTeX normalization, boilerplate stripping, and fallback selection.
 */
export function loadCleanPapers(targetDbPath = dbPath, documentPrefix = cfg.documentPrefix, coalesced = false) {
  const py = resolvePython();
  const stdout = execFileSync(
    py,
    ['-m', 'pipeline.core.text', '--export-staging', targetDbPath, '--prefix', documentPrefix,
      ...(coalesced ? ['--coalesced'] : [])],
    {
      cwd: ROOT,
      env: { ...process.env, PYTHONPATH: ROOT },
      encoding: 'utf8',
      maxBuffer: 512 * 1024 * 1024,
    },
  );
  const lines = stdout.split('\n').filter(Boolean);
  let noText = 0;
  const rows = [];
  for (const line of lines) {
    const obj = JSON.parse(line);
    if (obj._meta) {
      noText = obj.no_text || 0;
      continue;
    }
    rows.push(obj);
  }
  return { rows, noText };
}

/** Sort pending embedding items by text length ascending (ties broken deterministically by id) to cut padding waste. */
export function sortTodoByLength(todo) {
  return [...todo].sort((a, b) => (a.text.length - b.text.length) || a.id.localeCompare(b.id));
}

export const textHash = (text) => createHash('sha1')
  .update(modelId + '|' + cfg.dtype + '|' + cfg.pooling + (cfg.maxLength === 512 ? '' : '|' + cfg.maxLength) + '|' + text)
  .digest('hex');

async function embedInto(db, table, rows, { limit, getExtractor, isStopping, label }) {
  const rawTodo = [];
  let upToDate = 0;
  for (const r of rows) {
    const h = textHash(r.text);
    if (r.text_hash === h) upToDate++;
    else if (rawTodo.length < limit) rawTodo.push({ id: r.id, text: r.text, h });
  }
  const todo = sortTodoByLength(rawTodo);
  console.log(`${label}: ${rows.length} papers; ${upToDate} already up to date; ${todo.length} to embed with ${modelId} (${cfg.dtype}).`);
  if (!todo.length) return 0;

  const extractor = await getExtractor();
  const upsert = db.prepare(`INSERT INTO ${table} (paper_id, model, text_hash, dim, vec) VALUES (?, ?, ?, ?, ?)
    ON CONFLICT(paper_id) DO UPDATE SET model=excluded.model, text_hash=excluded.text_hash, dim=excluded.dim, vec=excluded.vec`);
  const writeBatch = db.transaction((items, data, dim) => {
    items.forEach((it, j) => {
      const v = data.subarray(j * dim, (j + 1) * dim);
      upsert.run(it.id, modelId, it.h, dim, Buffer.from(v.buffer, v.byteOffset, v.byteLength));
    });
  });

  const t0 = Date.now();
  let done = 0, lastLog = 0;
  for (let i = 0; i < todo.length && !isStopping(); i += BATCH) {
    const items = todo.slice(i, i + BATCH);
    const out = await extractor(items.map((it) => it.text), {
      pooling: cfg.pooling, normalize: true, truncation: true, max_length: cfg.maxLength,
    });
    const dim = out.dims[1];
    if (dim !== cfg.dim) throw new Error(`Model returned dim ${dim}, config says ${cfg.dim}`);
    writeBatch(items, Float32Array.from(out.data), dim);
    done += items.length;
    const secs = (Date.now() - t0) / 1000;
    if (secs - lastLog >= 30 || done === todo.length) {
      lastLog = secs;
      const rate = done / Math.max(secs, 1e-6);
      console.log(`  ${done}/${todo.length}  ${rate.toFixed(1)} papers/s  ~${((todo.length - done) / rate / 60).toFixed(0)} min left`);
    }
  }
  return done;
}

async function main(limit = Infinity, threads = undefined) {
  // The tables come from init_db (pipeline/db/connection.py), which the text export runs first.
  const own = loadCleanPapers(dbPath, cfg.documentPrefix);
  if (own.noText > own.rows.length * 0.5) {
    console.warn(`Warning: ${own.noText}/${own.rows.length} papers have no enrichment yet. Run enrich_papers.py first for good vectors.`);
  }
  const combined = loadCleanPapers(dbPath, cfg.documentPrefix, true);

  const db = new Database(dbPath);
  try {
    db.pragma('journal_mode = WAL');
    db.pragma('busy_timeout = 30000');

    // A kept paper's combined vector goes once deduplication no longer adds anything to that paper.
    const kept = new Set(combined.rows.map((r) => r.id));
    const stale = db.prepare('SELECT paper_id FROM paper_embeddings_coalesced').all()
      .map((r) => r.paper_id).filter((id) => !kept.has(id));
    if (stale.length) {
      const del = db.prepare('DELETE FROM paper_embeddings_coalesced WHERE paper_id = ?');
      db.transaction((ids) => ids.forEach((id) => del.run(id)))(stale);
      console.log(`Removed ${stale.length} combined vector(s) of papers deduplication no longer adds to.`);
    }

    let extractor = null;
    const getExtractor = async () => {
      if (!extractor) {
        console.log('Loading model (downloads ~35 MB on first run)...');
        extractor = await pipeline('feature-extraction', cfg.model, {
          revision: cfg.revision,
          dtype: cfg.dtype,
          ...(threads ? { session_options: { intraOpNumThreads: threads } } : {}),
        });
      }
      return extractor;
    };

    let stopping = false;
    process.on('SIGINT', () => { if (stopping) process.exit(130); stopping = true; console.log('\nStopping after this batch (progress is saved)...'); });
    const isStopping = () => stopping;

    const t0 = Date.now();
    const ownDone = await embedInto(db, 'paper_embeddings', own.rows, { limit, getExtractor, isStopping, label: 'Own texts' });
    const combinedDone = await embedInto(db, 'paper_embeddings_coalesced', combined.rows,
      { limit, getExtractor, isStopping, label: 'Combined texts of kept papers' });
    const secs = (Date.now() - t0) / 1000;
    console.log(`${stopping ? 'Stopped' : 'Done'}: embedded ${ownDone + combinedDone} texts in ${(secs / 60).toFixed(1)} min on ${threads || os.cpus().length} threads.`);
  } finally {
    db.close();
  }
}

if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  const { limit, threads } = parseArgs(process.argv.slice(2));
  await main(limit, threads);
}
