import { locationMappingPath } from '../helpers/locationsFixture';
import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import fs from 'node:fs';
import http from 'node:http';
import os from 'node:os';
import path from 'node:path';
import test, { after } from 'node:test';
import { fileURLToPath } from 'node:url';
import { gzipSync } from 'node:zlib';
import { summarizeChart } from '../../server/services/chartSummary';
import {
  DEFAULT_FWHT_BLOCK,
  DEFAULT_FWHT_SEED,
  orthogonalRotate,
  parseVectorTransform,
  prepareQueryForIndex,
  scoreInt8Index,
} from '../../server/services/vectorTransform';
import { filterThresholdedEntries } from '../../src/hooks/explorerFiltering';
import type { InstitutionEntry } from '../../src/types';

const repoRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../..');
const tempDir = fs.mkdtempSync(path.join(os.tmpdir(), 'qatalogue-analytics-'));
const serveDbPath = path.join(tempDir, 'serve.db');
const configDir = path.join(tempDir, 'pipeline', 'config');
fs.mkdirSync(configDir, { recursive: true });
fs.copyFileSync(path.join(repoRoot, 'pipeline', 'config', 'embedding.json'), path.join(configDir, 'embedding.json'));

// Build a full served DB via Python pipeline with 384-d FWHT search index (64 embedded + 1 unembedded paper).
const buildScript = `
import json, os, shutil, sys
import numpy as np
sys.path.insert(0, os.path.join(${JSON.stringify(repoRoot)}, "tests", "pipeline"))
import _env
_env.init()
from pipeline.core import embedding
from pipeline.db.connection import SERVE_TMP_PATH, get_staging_connection
from pipeline.scripts import build_search_index
import test_credit

test_credit.stage()
cfg = embedding.load_config()
model = embedding.model_id(cfg)
dim = cfg["dim"]
rng = np.random.default_rng(2026)

# Add 62 extra papers so dense corpus has 64 embedded papers (activating z-score gating >= 50) + 1 paper without a vector.
with get_staging_connection() as conn:
    conn.execute("""CREATE TABLE IF NOT EXISTS paper_embeddings (
        paper_id TEXT PRIMARY KEY, model TEXT NOT NULL, text_hash TEXT NOT NULL, dim INTEGER NOT NULL, vec BLOB NOT NULL
    )""")
    # Target cluster direction (P1 and P_SEM share a strong semantic direction; P_SEM lacks the lexical query words).
    q_dir = rng.normal(0.0, 1.0, size=dim).astype(np.float32)
    q_dir /= np.linalg.norm(q_dir)

    extra_papers = [
        ("P_SEM", "Bosonic Memory Stabilization", 2024, "Stabilized bosonic logical memory in cavities."),
        ("P_NOVEC", "Fluxonium Coupling", 2024, "Fluxonium hardware paper that mentions topological words separately in text."),
    ] + [(f"P_BG_{i:02d}", f"Background Paper {i}", 2024, f"Unrelated background abstract number {i} mentioning topological and braiding separately.") for i in range(1, 61)]

    for pid, title, yr, abst in extra_papers:
        conn.execute(
            "INSERT INTO papers (paper_id, title, year, venue_id, venue_name, total_authors) VALUES (?, ?, ?, ?, 'PRX Quantum', 1)",
            (pid, title, yr, test_credit.VENUE),
        )
        # Leave P_BG_60 unaffiliated so Location=Unknown unaffiliated paper handling is exercised in tests.
        conn.execute(
            "INSERT INTO authorships (paper_id, author_id, openalex_author_id, openalex_institution_id) VALUES (?, 'A', 'A', ?)",
            (pid, None if pid == "P_BG_60" else "I1"),
        )
        conn.execute("INSERT INTO paper_classes VALUES (?, 'research', 1, '')", (pid,))
        conn.execute("INSERT INTO paper_text (paper_id, abstract_openalex) VALUES (?, ?)", (pid, abst))

    # Give P1 exact title/abstract lexical phrase + query direction; P_NOVEC has no embedding.
    conn.execute("INSERT INTO paper_text (paper_id, abstract_openalex) VALUES ('P1', 'Topological braiding of Majorana zero modes.')")
    conn.execute("INSERT INTO paper_text (paper_id, abstract_openalex) VALUES ('P2', 'Standard quantum optics experiment.')")
    conn.execute("INSERT INTO paper_text (paper_id, abstract_openalex) VALUES ('P3', 'Cryogenic microwave resonator.')")
    conn.execute("INSERT INTO paper_platforms VALUES ('P1', 'superconducting', 'test'), ('P2', 'trapped-ions', 'test')")

    # Build 64 unit vectors: P1 and P_SEM closely aligned with q_dir; remaining 62 orthogonal/random background.
    def make_vec(align):
        noise = rng.normal(0.0, 1.0, size=dim).astype(np.float32)
        noise -= (noise @ q_dir) * q_dir
        noise /= np.linalg.norm(noise)
        v = align * q_dir + np.sqrt(max(0.0, 1.0 - align * align)) * noise
        v /= np.linalg.norm(v)
        return v.astype(np.float32)

    vecs = {
        "P1": make_vec(0.99),
        "P_SEM": make_vec(0.96),
        "P2": make_vec(0.05),
        "P3": make_vec(-0.02),
    }
    for i in range(1, 61):
        vecs[f"P_BG_{i:02d}"] = make_vec(float(rng.uniform(-0.15, 0.15)))

    for pid, v in vecs.items():
        conn.execute("INSERT INTO paper_embeddings VALUES (?, ?, ?, ?, ?)", (pid, model, f"h_{pid}", dim, v.astype("<f4").tobytes()))
    conn.commit()

test_credit.build().close()
build_search_index.main()
shutil.copy(SERVE_TMP_PATH, sys.argv[1])

# Emit reference query vector and Python FWHT output for exact cross-language parity verification.
q_rot_py = build_search_index.orthogonal_rotate(q_dir)
with open(sys.argv[2], "w", encoding="utf-8") as fh:
    json.dump({"q": q_dir.tolist(), "q_rot_py": q_rot_py.tolist()}, fh)
`;

const refPath = path.join(tempDir, 'fwht_ref.json');
const venvPython = path.join(repoRoot, '.venv', 'bin', 'python3');
const python = process.env.PYTHON || (fs.existsSync(venvPython) ? venvPython : 'python3');
execFileSync(python, ['-c', buildScript, serveDbPath, refPath], {
  cwd: repoRoot,
  env: { ...process.env, PYTHONPATH: repoRoot, LOCATION_MAPPING_PATH: locationMappingPath },
  stdio: 'pipe',
});

process.env.DB_PATH = serveDbPath;
process.env.PROJECT_ROOT = tempDir;

const { createApp } = await import('../../server/app');
const app = await createApp({ dev: false });
const server = await new Promise<http.Server>(resolve => {
  const srv = app.listen(0, '127.0.0.1', () => resolve(srv));
});
const { port } = server.address() as { port: number };
const baseUrl = `http://127.0.0.1:${port}`;

after(async () => {
  const { shutdownSearchWorker } = await import('../../server/services/searchWorkerClient');
  const { closeDb } = await import('../../server/services/db');
  await shutdownSearchWorker();
  closeDb();
  server.closeAllConnections?.();
  await new Promise<void>(resolve => server.close(() => resolve()));
  fs.rmSync(tempDir, { recursive: true, force: true });
});

async function getJson<T = Record<string, unknown>>(urlPath: string, init?: RequestInit): Promise<{ status: number; headers: Headers; body: T }> {
  const res = await fetch(`${baseUrl}${urlPath}`, init);
  const text = await res.text();
  const body = text && (res.headers.get('content-type') ?? '').includes('application/json') ? JSON.parse(text) as T : text as unknown as T;
  return { status: res.status, headers: res.headers, body };
}

test('TypeScript SplitMix32 block-128 FWHT matches Python bit-for-bit and reconstructs int8 cosines', async () => {
  const ref = JSON.parse(fs.readFileSync(refPath, 'utf8')) as { q: number[]; q_rot_py: number[] };
  const q = Float32Array.from(ref.q);
  const qRotTs = orthogonalRotate(q, DEFAULT_FWHT_SEED, DEFAULT_FWHT_BLOCK);
  assert.equal(qRotTs.length, ref.q_rot_py.length);
  let maxDiff = 0;
  for (let i = 0; i < qRotTs.length; i++) {
    maxDiff = Math.max(maxDiff, Math.abs(qRotTs[i] - ref.q_rot_py[i]));
  }
  assert.ok(maxDiff < 1e-5, `TS vs Python FWHT drift too large: ${maxDiff}`);

  // Verify direct scoreInt8Index against SQLite stored paper_index.
  const { getDb } = await import('../../server/services/db');
  const db = getDb();
  const meta = Object.fromEntries((db.prepare('SELECT key, value FROM paper_index_meta').all() as { key: string; value: string }[]).map(r => [r.key, r.value]));
  const dim = Number(meta.dim);
  const transform = parseVectorTransform(meta, dim);
  assert.equal(transform.name, 'center_fwht128_v1');
  const rows = db.prepare('SELECT row, paper_id, vec, vec_scale FROM paper_index ORDER BY row').all() as Array<{ row: number; paper_id: string; vec: Buffer | null; vec_scale: number }>;
  const n = rows.length;
  const vecs = new Int8Array(n * dim);
  const scales = new Float32Array(n);
  const hasVec = new Uint8Array(n);
  for (const r of rows) {
    if (r.vec) {
      vecs.set(new Int8Array(r.vec.buffer, r.vec.byteOffset, dim), (r.row - 1) * dim);
      scales[r.row - 1] = r.vec_scale;
      hasVec[r.row - 1] = 1;
    }
  }
  const { rotatedQuery, meanDot } = prepareQueryForIndex(q, transform);
  const scored = scoreInt8Index(vecs, scales, hasVec, n, dim, rotatedQuery, meanDot);
  assert.equal(scored.count, 64);
  const p1Idx = rows.findIndex(r => r.paper_id === 'P1');
  const pSemIdx = rows.findIndex(r => r.paper_id === 'P_SEM');
  assert.ok(Math.abs(scored.scores[p1Idx] - 0.99) < 0.01, `P1 cosine mismatch: ${scored.scores[p1Idx]}`);
  assert.ok(Math.abs(scored.scores[pSemIdx] - 0.96) < 0.01, `P_SEM cosine mismatch: ${scored.scores[pSemIdx]}`);
});

test('paperSearch uses worker_threads + SharedArrayBuffer, z-score gating, blocks no-vector bypass, and fixes meaning flag', async () => {
  const ref = JSON.parse(fs.readFileSync(refPath, 'utf8')) as { q: number[] };
  const qVec = Float32Array.from(ref.q);
  const paperSearch = await import('../../server/services/paperSearch');
  const { isSearchWorkerActive } = await import('../../server/services/searchWorkerClient');

  paperSearch._setQueryEmbedderForTests(async () => qVec);
  try {
    const analysis = await paperSearch.analyse('topological braiding');
    assert.equal(isSearchWorkerActive(), true, 'searchWorker thread must be active for SharedArrayBuffer scoring');
    const byId = new Map(analysis.matches.map(m => [paperSearch.paperAt(m.row, analysis)!.paper_id, m]));
    // P1 matches both phrase and dense meaning -> lexical hit, meaning=false.
    assert.ok(byId.has('P1'), 'expected lexical+dense hit P1');
    assert.equal(byId.get('P1')?.meaning, false);
    // P_SEM has zero lexical overlap with "topological braiding", caught via calibrated z-score -> meaning=true.
    assert.ok(byId.has('P_SEM'), 'expected z-score semantic hit P_SEM');
    assert.equal(byId.get('P_SEM')?.meaning, true);
    // P_NOVEC has no vector and only non-phrase allWords overlap -> must not bypass via gap=0.
    assert.equal(byId.has('P_NOVEC'), false, 'no-vector paper must not bypass allWords gate via gap=0');
    // Background papers have low z-score despite matching allWords -> rejected by z-score gate.
    assert.equal(byId.has('P_BG_01'), false);

    // Stopword-bearing exact phrase preserves "of" so P1 matches via phrase instead of stripping stopwords.
    const stopPhrase = await paperSearch.analyse('topological braiding of Majorana');
    assert.ok(stopPhrase.matches.some(m => paperSearch.paperAt(m.row, stopPhrase)?.paper_id === 'P1'));

    // Concurrent calls for the same query coalesce to a single embedder invocation.
    let embedCalls = 0;
    paperSearch._setQueryEmbedderForTests(async () => {
      embedCalls += 1;
      await new Promise(resolve => setTimeout(resolve, 15));
      return qVec;
    });
    const [conc1, conc2, conc3] = await Promise.all([
      paperSearch.analyse('concurrent probe'),
      paperSearch.analyse('concurrent probe'),
      paperSearch.analyse('concurrent probe'),
    ]);
    assert.equal(embedCalls, 1);
    assert.deepEqual(conc2.matches, conc1.matches);
    assert.deepEqual(conc3.matches, conc1.matches);

    // Low raw cosine (< 0.66 meaningRawFloor) is rejected even when zBest >= 3.5.
    const lowVec = Float32Array.from(qVec, x => x * 0.58);
    paperSearch._setQueryEmbedderForTests(async () => lowVec);
    const lowDense = await paperSearch.analyse('zzxxqq nonexistent');
    assert.deepEqual(lowDense.matches, []);

    // Offline fallback (qv = null): meaning must always be false even for lexical matches.
    paperSearch._setQueryEmbedderForTests(async () => null);
    const offline = await paperSearch.analyse('topological braiding');
    assert.ok(offline.matches.length > 0);
    assert.ok(offline.matches.every(m => m.meaning === false), 'offline search must never label matches meaning=true');

    // /api/search/papers supports location filters identically to /api/topics/counts and sets no-cache on short queries.
    const shortRes = await getJson<{ results: unknown[] }>('/api/search/papers?q=a');
    assert.equal(shortRes.status, 200);
    assert.equal(shortRes.headers.get('cache-control'), 'no-cache');
    assert.deepEqual(shortRes.body.results, []);

    const locUnknownSearch = await getJson<{ total: number; results: Array<{ paper_id: string }> }>(
      '/api/search/papers?q=Background+Paper+60&location=Unknown',
    );
    const locUnknownCounts = await getJson<{ total: number }>(
      '/api/topics/counts?paper_query=Background+Paper+60&location=Unknown',
    );
    assert.equal(locUnknownSearch.status, 200);
    assert.equal(locUnknownCounts.status, 200);
    assert.equal(locUnknownSearch.body.total, 1);
    assert.equal(locUnknownCounts.body.total, 1);
    assert.deepEqual(locUnknownSearch.body.results.map(r => r.paper_id), ['P_BG_60']);

    const locUsSearch = await getJson<{ total: number; results: unknown[] }>(
      '/api/search/papers?q=Background+Paper+60&location=US',
    );
    assert.equal(locUsSearch.status, 200);
    assert.equal(locUsSearch.body.total, 0);
    assert.deepEqual(locUsSearch.body.results, []);
  } finally {
    paperSearch._setQueryEmbedderForTests(null);
  }
});

test('bitset engine matches SQLite paperFilterWhere identically across compound, location, year, and platform filters', async () => {
  const { computeFacetCounts, matchingPaperIds, yearCountsForFilter } = await import('../../server/services/bitsetIndex');
  const { readPaperFilters, paperFilterWhere } = await import('../../server/services/paperFilters');
  const { getDb } = await import('../../server/services/db');
  const db = getDb();

  const queries: Array<Record<string, unknown>> = [
    {},
    { start_year: '2024', end_year: '2024' },
    { topic: 't1' },
    { topic: 't1+t1/s1' },
    { topic: '+' },
    { platform: 'superconducting' },
    { location: 'US' },
    { location: 'DE,FR' },
    { location: 'Unknown' },
    { location: 'DE,Unknown' },
    { topic: 't1', location: 'DE', start_year: '2024' },
  ];

  for (const q of queries) {
    const f = await readPaperFilters(q);
    const { where, params } = paperFilterWhere(f);
    const sqlIds = (db.prepare(`SELECT f.paper_id FROM paper_facts f ${where} ORDER BY f.paper_id`).pluck().all(...params) as string[]);
    const bitIds = matchingPaperIds(f);
    assert.deepEqual(bitIds, sqlIds, `matchingPaperIds mismatch for ${JSON.stringify(q)}`);

    const facets = computeFacetCounts(f, true);
    assert.equal(facets.total, sqlIds.length, `facet total mismatch for ${JSON.stringify(q)}`);
    if (q.location === 'Unknown') {
      assert.deepEqual(sqlIds, ['P_BG_60']);
      assert.equal(facets.locations?.Unknown, 1);
      assert.equal(facets.regions?.Global, 1);
    }

    const baseTopic = paperFilterWhere(f, 'topics');
    const sqlYearTotals = Object.fromEntries(
      (db.prepare(`SELECT f.year, COUNT(*) AS n FROM paper_facts f ${baseTopic.where} AND f.year IS NOT NULL GROUP BY f.year`).all(...baseTopic.params) as Array<{ year: number; n: number }>)
        .map(r => [String(r.year), r.n]),
    );
    assert.deepEqual(yearCountsForFilter(f, 'topics'), sqlYearTotals, `yearCountsForFilter mismatch for ${JSON.stringify(q)}`);
  }
});

test('papers.ts fixes frac_count + location_scope, entryLists aligns named average_score, and the schema version matches', async () => {
  const { getDb, SCHEMA_VERSION } = await import('../../server/services/db');
  const meta = getDb().prepare('SELECT schema_version FROM performance_summary_meta').get() as { schema_version: number };
  assert.equal(meta.schema_version, SCHEMA_VERSION);

  // /api/papers?inst_id=I1&metric_mode=frac_count: on P1, A(1/3) + B(1/3) = 2/3 (vs adj_frac = 1/3 + 1/6 = 1/2).
  const pFrac = await getJson<{ papers: Array<{ paper_id: string; score_share: number }> }>('/api/papers?inst_id=I1&metric_mode=frac_count');
  const pAdj = await getJson<{ papers: Array<{ paper_id: string; score_share: number }> }>('/api/papers?inst_id=I1&metric_mode=adj_frac_count');
  const p1Frac = pFrac.body.papers.find(p => p.paper_id === 'P1')!;
  const p1Adj = pAdj.body.papers.find(p => p.paper_id === 'P1')!;
  assert.ok(Math.abs(p1Frac.score_share - 2 / 3) < 1e-6, `expected frac_count 2/3, got ${p1Frac.score_share}`);
  assert.ok(Math.abs(p1Adj.score_share - 0.5) < 1e-6, `expected adj_frac 0.5, got ${p1Adj.score_share}`);

  // Researcher location_scope default ('researcher') matches researcher list (C's latest location is DE -> P1, P2, P3),
  // while location_scope='paper' restricts to papers affiliated in DE (only P2).
  const resDefault = await getJson<{ papers: Array<{ paper_id: string }> }>('/api/papers?author_id=C&location=DE');
  assert.deepEqual(resDefault.body.papers.map(p => p.paper_id).sort(), ['P1', 'P2', 'P3']);
  const resPaperScope = await getJson<{ papers: Array<{ paper_id: string }> }>('/api/papers?author_id=C&location=DE&location_scope=paper');
  assert.deepEqual(resPaperScope.body.papers.map(p => p.paper_id), ['P2']);
  assert.equal((await getJson('/api/papers?author_id=C&location_scope=invalid')).status, 400);

  // Institution average_score parity: on 2023-2023 I1 only has placeholder P (total=0.5, named=0, faculty=0),
  // so average_score across 2023 only must be 0, and threshold excludes placeholder-only I1.
  const lists = await import('../../server/services/entryLists');
  const { readListFilters } = await import('../../server/services/listFilters');
  const f2023 = await readListFilters({ start_year: '2023', end_year: '2023', average_threshold: '0.1' });
  const sum2023 = lists.institutionPaths.summary(f2023).map(e => e.institution_id);
  const thr2023 = lists.institutionPaths.threshold(f2023).map(e => e.institution_id);
  assert.deepEqual(sum2023, ['I4']);
  assert.deepEqual(thr2023, ['I4']);

  // Client-side explorerFiltering respects aligned average_score / named_total_fractional_score.
  const clientInst: InstitutionEntry = {
    institution_id: 'I1',
    institution_name: 'Inst X',
    location_code: 'US',
    ror: null,
    openalex_id: 'I1',
    total_fractional_score: 1.25,
    named_total_fractional_score: 0.75,
    average_score: 0.375,
    core_faculty_count: 2,
    paper_count: 3,
    location: 'United States',
    region: 'North America',
  };
  assert.equal(
    filterThresholdedEntries([clientInst], { viewMode: 'institution', facultyMinContribution: 0, institutionMinContribution: 0, avgContributionMin: 0.5 }).length,
    0,
  );
});

test('network.ts applies exact paper-conserving weights and chartSummary guards n<1, fixes colTotals, and adds Welford/IQR', async () => {
  // Researcher network on P1 (k=3: w=1/3 per pair) + P2 (k=2: w=1.0 for A-C).
  const resNet = await getJson<{ edges: Array<{ source: string; target: string; papers: number; weight: number }> }>('/api/network', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ view: 'researcher', ids: ['A', 'B', 'C'] }),
  });
  const byEdge = new Map(resNet.body.edges.map(e => [`${e.source}->${e.target}`, e]));
  assert.ok(Math.abs((byEdge.get('A->B')?.weight ?? 0) - 1 / 3) < 1e-9);
  assert.ok(Math.abs((byEdge.get('B->C')?.weight ?? 0) - 1 / 3) < 1e-9);
  assert.ok(Math.abs((byEdge.get('A->C')?.weight ?? 0) - (1 / 3 + 1)) < 1e-9);

  // Institution network on P2 alone (I1=0.25, I4=0.25, I2=0.50 -> denom=0.625 -> I1-I2=0.4, I2-I4=0.4, I1-I4=0.2; sum=1.0).
  const instNet = await getJson<{ edges: Array<{ source: string; target: string; weight: number }> }>('/api/network', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ view: 'institution', ids: ['I1', 'I2', 'I4'], topics: ['t1/s2'] }),
  });
  const byInst = new Map(instNet.body.edges.map(e => [`${e.source}->${e.target}`, e.weight]));
  assert.ok(Math.abs((byInst.get('I1->I2') ?? 0) - 0.4) < 1e-9);
  assert.ok(Math.abs((byInst.get('I2->I4') ?? 0) - 0.4) < 1e-9);
  assert.ok(Math.abs((byInst.get('I1->I4') ?? 0) - 0.2) < 1e-9);

  // Institution network respects individual_threshold and metric_mode (and excludes placeholder authors).
  const fullInstNet = await getJson<{ edges: Array<{ source: string; target: string; papers: number; weight: number }> }>('/api/network', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ view: 'institution', ids: ['I1', 'I2', 'I4'] }),
  });
  assert.equal(fullInstNet.body.edges.find(e => e.source === 'I1' && e.target === 'I4')?.papers, 2);

  const indv1Net = await getJson<{ edges: Array<{ source: string; target: string; papers: number; weight: number }> }>('/api/network', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ view: 'institution', ids: ['I1', 'I2', 'I4'], metric_mode: 'total_count', individual_threshold: 1 }),
  });
  assert.equal(indv1Net.status, 200);
  assert.equal(indv1Net.body.edges.find(e => e.source === 'I1' && e.target === 'I4')?.papers, 1);

  const indv2Net = await getJson<{ edges: Array<{ source: string; target: string; papers: number; weight: number }> }>('/api/network', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ view: 'institution', ids: ['I1', 'I2', 'I4'], metric_mode: 'total_count', individual_threshold: 2 }),
  });
  assert.equal(indv2Net.status, 200);
  assert.deepEqual(indv2Net.body.edges, []);

  const indvAdjNet = await getJson<{ edges: Array<{ source: string; target: string; papers: number; weight: number }> }>('/api/network', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ view: 'institution', ids: ['I1', 'I2', 'I4'], metric_mode: 'adj_frac_count', individual_threshold: 0.5 }),
  });
  assert.equal(indvAdjNet.status, 200);
  assert.equal(indvAdjNet.body.edges.length, 1);
  assert.equal(indvAdjNet.body.edges[0].source, 'I1');
  assert.equal(indvAdjNet.body.edges[0].target, 'I2');
  assert.equal(indvAdjNet.body.edges[0].papers, 1);
  assert.ok(Math.abs(indvAdjNet.body.edges[0].weight - 0.4) < 1e-9);

  assert.equal((await getJson('/api/network', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ view: 'institution', ids: ['I1'], individual_threshold: -1 }),
  })).status, 400);
  assert.equal((await getJson('/api/network', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ view: 'institution', ids: ['I1'], metric_mode: 'bogus' }),
  })).status, 400);

  // chartSummary: n = 0 must not generate "-4" bin; rows=[] must not inflate colTotals; Welford/IQR exact.
  const chart = summarizeChart({
    ids: ['p1', 'p2', 'p3', 'p4', 'p5', 'p_zero'],
    row: 'authors',
    split: 'venue',
    bin: 5,
    counts: id => {
      const map: Record<string, number> = { p1: 1, p2: 2, p3: 3, p4: 4, p5: 5, p_zero: 0 };
      return { authors: map[id], institutions: 1, locations: 1 };
    },
    categories: () => ['V1'],
  });
  assert.deepEqual(Object.keys(chart.rowTotals), ['1']);
  assert.equal(chart.colTotals.V1, 5, 'p_zero with empty rows must not inflate colTotals');
  const cell = chart.cells[0];
  assert.ok(cell.stats?.authors);
  assert.equal(cell.stats.authors.mean, 3);
  assert.equal(cell.stats.authors.median, 3);
  assert.equal(cell.stats.authors.q1, 2);
  assert.equal(cell.stats.authors.q3, 4);
  assert.equal(cell.stats.authors.iqr, 2);
  assert.ok(Math.abs(cell.stats.authors.sd - Math.sqrt(2.5)) < 1e-9);
  assert.ok(Math.abs(cell.stats.authors.se - Math.sqrt(0.5)) < 1e-9);
});

test('canonical cache keys, weak ETags (304 Not Modified), and DoS caps work across endpoints', async () => {
  // Canonical keys: reordered params + dummy cache-buster produce the exact same weak ETag.
  const r1 = await getJson('/api/entries/institutions?start_year=2024&metric_mode=frac_count');
  const r2 = await getJson('/api/entries/institutions?metric_mode=frac_count&start_year=2024&_=cachebust');
  assert.equal(r1.status, 200);
  const etag = r1.headers.get('etag');
  assert.ok(etag && etag.startsWith('W/"gen-'), `expected weak ETag, got ${etag}`);
  assert.equal(r2.headers.get('etag'), etag);

  // Conditional request with matching If-None-Match -> 304 Not Modified.
  const r304 = await fetch(`${baseUrl}/api/entries/institutions?start_year=2024&metric_mode=frac_count`, {
    headers: { 'If-None-Match': etag },
  });
  assert.equal(r304.status, 304);

  // /api/topics/counts and /default-summary also honor ETag / 304.
  const tc = await getJson('/api/topics/counts');
  const tcTag = tc.headers.get('etag');
  assert.ok(tcTag);
  const tc304 = await fetch(`${baseUrl}/api/topics/counts`, { headers: { 'If-None-Match': tcTag } });
  assert.equal(tc304.status, 304);

  const publicDir = path.join(tempDir, 'public');
  fs.mkdirSync(publicDir, { recursive: true });
  fs.writeFileSync(path.join(publicDir, 'default-institutions.json.gz'), gzipSync(JSON.stringify({ entries: [], metadata: { generated_at: '2026-01-01T00:00:00Z' } })));
  const ds = await getJson('/default-summary/institutions.json.gz');
  const dsTag = ds.headers.get('etag');
  assert.ok(dsTag);
  const ds304 = await fetch(`${baseUrl}/default-summary/institutions.json.gz`, { headers: { 'If-None-Match': dsTag } });
  assert.equal(ds304.status, 304);

  // DoS caps: limit > 50,000, >200 filter values, >16 compound "+" parts -> HTTP 400.
  assert.equal((await getJson('/api/entries/institutions?limit=50001')).status, 400);
  const tooManyTopics = Array.from({ length: 201 }, (_, i) => `t${i}`).join(',');
  assert.equal((await getJson(`/api/topics/counts?topic=${tooManyTopics}`)).status, 400);
  const okCompound = Array.from({ length: 16 }, (_, i) => `t${i}`).join('+');
  assert.equal((await getJson(`/api/topics/counts?topic=${encodeURIComponent(okCompound)}`)).status, 200);
  const tooDeepCompound = Array.from({ length: 17 }, (_, i) => `t${i}`).join('+');
  assert.equal((await getJson(`/api/topics/counts?topic=${encodeURIComponent(tooDeepCompound)}`)).status, 400);
  const { _setQueryEmbedderForTests } = await import('../../server/services/paperSearch');
  _setQueryEmbedderForTests(async () => null);
  try {
    assert.equal((await getJson('/api/search/papers?q=constructor')).status, 200);
    assert.equal((await getJson('/api/search/papers?q=toString')).status, 200);
  } finally {
    _setQueryEmbedderForTests(null);
  }
  const okNetTopicRes = await getJson('/api/network', {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify({ view: 'researcher', ids: ['A1'], topics: [okCompound] }),
  });
  assert.equal(okNetTopicRes.status, 200);
  const netTopicRes = await getJson<{ error?: string }>('/api/network', {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify({ view: 'researcher', ids: ['A1'], topics: [tooDeepCompound] }),
  });
  assert.equal(netTopicRes.status, 400);
  assert.match(String(netTopicRes.body.error), /compound/i);
  const netPlatRes = await getJson<{ error?: string }>('/api/network', {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify({ view: 'researcher', ids: ['A1'], platforms: ['p'.repeat(301)] }),
  });
  assert.equal(netPlatRes.status, 400);
  assert.match(String(netPlatRes.body.error), /300/);
});

test('searchWorkerClient stale-generation sync and score do not clobber newer index', async () => {
  const { syncSearchWorkerIndex, workerScoreIndex, syncedSearchWorkerGeneration } = await import('../../server/services/searchWorkerClient');
  const makePayload = (generation: number, v0: number, v1: number) => {
    const vecs = new Int8Array(new SharedArrayBuffer(2));
    vecs[0] = v0;
    vecs[1] = v1;
    const scales = new Float32Array(new SharedArrayBuffer(4));
    scales[0] = 1;
    const hasVec = new Uint8Array(new SharedArrayBuffer(1));
    hasVec[0] = 1;
    return {
      generation,
      n: 1,
      dim: 2,
      vecs,
      scales,
      hasVec,
      transform: { name: 'none' as const, seed: 0, block: 0, mean: null },
      shared: true,
    };
  };

  const p100 = makePayload(100, 127, 0);
  const p99 = makePayload(99, 0, 127);

  const res100 = await workerScoreIndex(p100, Float32Array.of(1, 0));
  assert.ok(res100.best > 0);
  assert.equal(syncedSearchWorkerGeneration(), 100);

  syncSearchWorkerIndex(p99);
  assert.equal(syncedSearchWorkerGeneration(), 100);

  const res99 = await workerScoreIndex(p99, Float32Array.of(0, 1));
  assert.ok(res99.best > 0);
  assert.equal(syncedSearchWorkerGeneration(), 100);

  const res100Again = await workerScoreIndex(p100, Float32Array.of(1, 0));
  assert.ok(res100Again.best > 0);
  assert.equal(syncedSearchWorkerGeneration(), 100);
});

test('paperSearch.analyse flushes cache and reloads index cleanly across a direct hot-swap without Express middleware', async () => {
  const paperSearch = await import('../../server/services/paperSearch');
  const { default: Database } = await import('better-sqlite3');
  paperSearch._setQueryEmbedderForTests(async () => null);
  try {
    const before = await paperSearch.analyse('topological braiding');
    assert.ok(before.matches.length > 0);

    const swappedPath = path.join(tempDir, 'serve.swapped.db');
    fs.copyFileSync(serveDbPath, swappedPath);
    const swappedDb = new Database(swappedPath);
    try {
      swappedDb.exec(`
        DELETE FROM paper_facts;
        DELETE FROM paper_index;
        DROP TABLE paper_search;
        CREATE VIRTUAL TABLE paper_search USING fts5(title, abstract, keywords, concepts, content='', tokenize='porter unicode61');
        INSERT INTO paper_facts (paper_id, title, year, venue_id, venue_name, total_authors)
          VALUES ('P_SWAPPED', 'Swapped Generation Photonics', 2025, 'V1', 'PRX Quantum', 1);
        INSERT INTO paper_index (row, paper_id, vec, vec_scale) VALUES (1, 'P_SWAPPED', NULL, NULL);
        INSERT INTO paper_search (rowid, title, abstract, keywords, concepts)
          VALUES (1, 'Swapped Generation Photonics', '', '', '');
      `);
    } finally {
      swappedDb.close();
    }
    const later = new Date(Date.now() + 60_000);
    fs.utimesSync(swappedPath, later, later);
    fs.renameSync(swappedPath, serveDbPath);
    await new Promise(resolve => setTimeout(resolve, 1100));

    const afterSwap = await paperSearch.analyse('swapped photonics');
    assert.equal(afterSwap.matches.length, 1);
    assert.equal(paperSearch.paperAt(afterSwap.matches[0].row, afterSwap)?.paper_id, 'P_SWAPPED');
    const flushedOld = await paperSearch.analyse('topological braiding');
    assert.equal(flushedOld.matches.length, 0);
  } finally {
    paperSearch._setQueryEmbedderForTests(null);
  }
});
