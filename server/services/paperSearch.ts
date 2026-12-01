/**
 * Paper search: word matching (SQLite FTS5 / BM25) and calibrated meaning matching (bge-small vectors) combined.
 *
 * Vectors are centered and orthogonally rotated via block-128 FWHT (vectorTransform.ts), stored in zero-copy
 * SharedArrayBuffer views, and scanned off the main Express event loop in searchWorker.ts.
 *
 * Calibrated query-standardized z-score gating (`z_i = (s_i - mu_q) / sigma_q`, `zGap = zBest - z_i`) replaces
 * fixed additive cosine gaps on full corpora (with raw cosine fallback on tiny <10-paper fixtures):
 *   - pasted full title in title                                             (pinned to top)
 *   - query phrase in title / abstract / keywords                             and zGap <= 4.5
 *   - title or keywords contain every query word                             and zGap <= 3.8
 *   - paper text contains every query word                                   and zGap <= 2.6
 *   - dense meaning alone: zBest >= 3.5, best >= 0.66, and zGap <= 1.1
 * Papers without vectors never get a free gap = 0 bypass; when dense vectors are active they require
 * strong lexical evidence (pinned, phrase, or title/keywords) and are never marked `meaning: true`.
 */
import fs from 'fs';
import path from 'path';
import { LRUCache } from 'lru-cache';
import { locationPaperMask } from './bitsetIndex';
import { databaseGeneration, getDb, onDatabaseChange } from './db';
import { publicDirectory, UnavailableError } from './utils';
import { embedQuery, embeddingConfig, embeddingId } from './embedder';
import { parseVectorTransform, type VectorTransformConfig } from './vectorTransform';
import { syncSearchWorkerIndex, workerScoreIndex } from './searchWorkerClient';

const RAW_RULES = { phraseGap: 0.22, titleKeywordsGap: 0.19, allWordsGap: 0.12, meaningGap: 0.05, meaningFloor: 0.70, rrfK: 60 };
const Z_RULES = { minCorpus: 50, minStd: 1e-4, phraseZGap: 4.5, titleKeywordsZGap: 3.8, allWordsZGap: 2.6, meaningZGap: 1.1, meaningZFloor: 3.5, meaningRawFloor: 0.66 };

const STOP = new Set(['a', 'an', 'and', 'are', 'as', 'at', 'be', 'by', 'can', 'do', 'does', 'for', 'from', 'how', 'in', 'into',
  'is', 'it', 'its', 'of', 'on', 'or', 'that', 'the', 'their', 'this', 'to', 'using', 'via', 'what', 'when', 'which', 'with']);
const MAX_QUERY_TERMS = 12;

const acronyms: Record<string, { label: string; expansion: string }> = (() => {
  const out: Record<string, { label: string; expansion: string }> = Object.create(null);
  try {
    const raw = JSON.parse(fs.readFileSync(path.join(publicDirectory, 'config', 'search_acronyms.json'), 'utf8')) as Record<string, unknown>;
    for (const [k, v] of Object.entries(raw)) {
      if (!k.startsWith('_')) out[k.toLowerCase()] = { label: k, expansion: String(v) };
    }
  } catch { /* search_acronyms.json is optional */ }
  return out;
})();

const EMPTY_STRINGS: readonly string[] = [];
const EMPTY_ROW_SET: ReadonlySet<number> = new Set<number>();

interface PaperMeta { paper_id: string; title: string; year: number | null; venue_id: string | null; venue_name: string | null; doi: string | null; topics: readonly string[]; platforms: readonly string[] }
/** One row of paper_index joined to its paper; topics and platforms are joined with \x1f. */
type IndexRow = Omit<PaperMeta, 'topics' | 'platforms'> & {
  row: number; vec: Buffer | null; vec_scale: number; topics: string | null; platforms: string | null;
};
interface Index {
  generation: number;
  n: number;
  dim: number;
  vecs: Int8Array;
  scales: Float32Array;
  hasVec: Uint8Array;
  shared: boolean;
  transform: VectorTransformConfig;
  papers: PaperMeta[];
}

let index: Index | null = null;
let queryEmbedderOverride: ((text: string) => Promise<Float32Array | null>) | null = null;

/** Test-only hook allowing deterministic offline tests of FWHT / z-score / worker scoring without HuggingFace downloads. */
export function _setQueryEmbedderForTests(fn: ((text: string) => Promise<Float32Array | null>) | null): void {
  queryEmbedderOverride = fn;
  analysisCache.clear();
  inFlightAnalyses.clear();
}

function allocBuffer(byteLength: number): { buf: SharedArrayBuffer | ArrayBuffer; shared: boolean } {
  if (typeof SharedArrayBuffer !== 'undefined') {
    return { buf: new SharedArrayBuffer(byteLength), shared: true };
  }
  return { buf: new ArrayBuffer(byteLength), shared: false };
}

function loadIndex(): Index {
  const gen = databaseGeneration();
  if (index && index.generation === gen) return index;
  const db = getDb();
  let metaRows: { key: string; value: string }[];
  try {
    metaRows = db.prepare('SELECT key, value FROM paper_index_meta').all() as { key: string; value: string }[];
  } catch (error) {
    const message = error instanceof Error ? error.message : String(error);
    if (/no such table/i.test(message)) {
      throw new UnavailableError('Paper search index is not built. Run `make search` and rebuild.');
    }
    throw error;
  }
  const meta = Object.fromEntries(metaRows.map(r => [r.key, r.value]));
  if (meta.model !== embeddingId || Number(meta.dim) !== embeddingConfig.dim
      || (meta.dtype && meta.dtype !== String(embeddingConfig.dtype))
      || (meta.pooling && meta.pooling !== embeddingConfig.pooling)) {
    throw new UnavailableError(`Paper vectors were built with ${meta.model}/${meta.dim}/${meta.dtype ?? '?'}/${meta.pooling ?? '?'}, but the server is configured for ${embeddingId}/${embeddingConfig.dim}/${String(embeddingConfig.dtype)}/${embeddingConfig.pooling}. Re-run make all.`);
  }
  const n = Number(db.prepare('SELECT COALESCE(MAX(row), 0) FROM paper_index').pluck().get() ?? 0);
  const dim = embeddingConfig.dim;
  const vecAlloc = allocBuffer(n * dim);
  const scaleAlloc = allocBuffer(n * 4);
  const hasAlloc = allocBuffer(n);
  const vecs = new Int8Array(vecAlloc.buf);
  const scales = new Float32Array(scaleAlloc.buf);
  const hasVec = new Uint8Array(hasAlloc.buf);
  const shared = vecAlloc.shared && scaleAlloc.shared && hasAlloc.shared;
  const transform = parseVectorTransform(meta, dim);
  const papers: PaperMeta[] = new Array(n);
  const stmt = db.prepare(`
    SELECT i.row, i.paper_id, i.vec, i.vec_scale, f.title, f.year, f.venue_id, f.venue_name, f.doi,
      (SELECT group_concat(pt.topic_id, char(31)) FROM paper_topics pt WHERE pt.paper_id = i.paper_id) AS topics,
      (SELECT group_concat(pp.platform_id, char(31)) FROM paper_platforms pp WHERE pp.paper_id = i.paper_id) AS platforms
    FROM paper_index i JOIN paper_facts f ON f.paper_id = i.paper_id ORDER BY i.row`);
  let loaded = 0;
  let vecCount = 0;
  for (const r of stmt.iterate() as Iterable<IndexRow>) {
    loaded++;
    const i = r.row - 1;
    if (i < 0 || i >= n) continue;
    if (r.vec && r.vec.byteLength === dim && Number.isFinite(r.vec_scale) && r.vec_scale > 0) {
      vecs.set(new Int8Array(r.vec.buffer, r.vec.byteOffset, dim), i * dim);
      scales[i] = r.vec_scale; hasVec[i] = 1;
      vecCount++;
    }
    papers[i] = { paper_id: r.paper_id, title: r.title, year: r.year, venue_id: r.venue_id, venue_name: r.venue_name, doi: r.doi,
      topics: r.topics ? String(r.topics).split('\x1f') : EMPTY_STRINGS,
      platforms: r.platforms ? String(r.platforms).split('\x1f') : EMPTY_STRINGS };
  }
  index = { generation: gen, n, dim, vecs, scales, hasVec, shared, transform, papers };
  syncSearchWorkerIndex(index);
  console.log(`Paper search index loaded: ${loaded} papers, ${vecCount} vectors (transform=${transform.name})`);
  return index;
}

// ---------- query parsing ----------
const tokens = (s: string) => s.toLowerCase().match(/[\p{L}\p{N}]+/gu) ?? [];
const quote = (words: string[]) => `"${words.join(' ').replace(/"/g, '')}"`;

interface ParsedQuery { terms: string[]; allTokens: string[]; expansions: { acronym: string; expansion: string }[]; denseText: string }

function parse(q: string): ParsedQuery {
  const allTokens = tokens(q).slice(0, 40);
  const terms = [...new Set(allTokens.filter(t => !STOP.has(t)))].slice(0, MAX_QUERY_TERMS);
  const expansions = terms.filter(t => acronyms[t]).map(t => ({ acronym: acronyms[t].label, expansion: acronyms[t].expansion }));
  const denseText = expansions.length ? `${q.trim()} (${expansions.map(e => e.expansion).join('; ')})` : q.trim();
  return { terms, allTokens, expansions, denseText };
}

/** FTS5 expression for one query term: the word, or the word OR its acronym expansion as a phrase. */
const termExpr = (t: string) => {
  const alt = acronyms[t] ? tokens(acronyms[t].expansion) : [];
  return alt.length ? `(${quote([t])} OR ${quote(alt)})` : quote([t]);
};

/** Trims only leading/trailing stopwords so interior stopwords and repeated tokens remain intact for exact phrases. */
function phraseTokensOf(allTokens: readonly string[]): string[] {
  let start = 0;
  let end = allTokens.length;
  while (start < end && STOP.has(allTokens[start])) start++;
  while (end > start && STOP.has(allTokens[end - 1])) end--;
  return allTokens.slice(start, Math.min(end, start + 16));
}

/** The query as a phrase; with acronyms, every acronym/expansion variant (at most 2 acronyms are varied). */
function phraseExpr(terms: string[]): string {
  let variants: string[][] = [[]];
  let varied = 0;
  for (const t of terms) {
    const parsedAlt = acronyms[t] && varied < 2 ? tokens(acronyms[t].expansion) : [];
    const alt = parsedAlt.length ? parsedAlt : null;
    if (alt) varied++;
    variants = variants.flatMap(v => (alt ? [[...v, t], [...v, ...alt]] : [[...v, t]]));
  }
  return variants.map(quote).join(' OR ');
}

// ---------- search ----------
/** reasons: fields containing every query word; meaning: matched strictly by dense meaning (never set when lexical or offline). */
export interface Match { row: number; reasons: string[]; meaning: boolean; pinned: boolean }
export interface Analysis { terms: string[]; expansions: ParsedQuery['expansions']; matches: Match[]; bestScore: number; papers?: readonly PaperMeta[]; idsJson?: string }

const analysisCache = new LRUCache<string, Analysis>({ max: 300, ttl: 30 * 60 * 1000 });
const inFlightAnalyses = new Map<string, Promise<Analysis>>();

// A replaced database means new papers, rows and vectors: drop the index and every analysis, and load the new index
// in the background so the first search after a rebuild does not wait for it.
onDatabaseChange(() => {
  index = null;
  analysisCache.clear();
  inFlightAnalyses.clear();
  setImmediate(warmPaperSearch);
});

export function analyse(rawQuery: string): Promise<Analysis> {
  return runAnalysis(rawQuery, true);
}

async function runAnalysis(rawQuery: string, allowRetry: boolean): Promise<Analysis> {
  // Check for a swapped serve.db before reading analysisCache or the cached index so FTS rowids never mix across generations.
  const gen = databaseGeneration();
  const key = rawQuery.trim().toLowerCase().replace(/\s+/g, ' ');
  const cached = analysisCache.get(key);
  if (cached) return cached;

  const flightKey = `${gen}\u0000${key}`;
  const inFlight = inFlightAnalyses.get(flightKey);
  if (inFlight) return inFlight;

  const promise = (async (): Promise<Analysis> => {
    const idx = loadIndex();
    const activeGen = idx.generation;
    const pq = parse(rawQuery);
    if (!pq.terms.length) return { terms: [], expansions: [], matches: [], bestScore: 0 };

    const db = getDb();
    // A query FTS5 cannot parse matches nothing; any other error (missing table, damaged index) is a real failure.
    const malformed = (error: unknown) => {
      const message = error instanceof Error ? error.message : String(error);
      return /fts5: syntax error|unterminated string|no such column/i.test(message);
    };
    const matchStmt = db.prepare('SELECT rowid AS r FROM paper_search WHERE paper_search MATCH ?');
    const rowsOf = (expr: string): Set<number> => {
      try {
        return new Set((matchStmt.all(expr) as { r: number }[]).map(x => x.r));
      } catch (error) {
        if (malformed(error)) return new Set();
        throw error;
      }
    };

    // Single ranked AND query captures all allWords hits with exact BM25 rank (never truncated by OR LIMIT 2000).
    const all = pq.terms.map(termExpr).join(' AND ');
    const allWords = new Set<number>();
    const bm25Rank = new Map<number, number>();
    try {
      const rankedAll = db.prepare(
        'SELECT rowid AS r FROM paper_search WHERE paper_search MATCH ? ORDER BY bm25(paper_search, 4.0, 1.0, 2.0, 1.0)',
      ).all(all) as { r: number }[];
      rankedAll.forEach((x, r) => {
        allWords.add(x.r);
        bm25Rank.set(x.r, r);
      });
    } catch (error) {
      if (!malformed(error)) throw error;
    }

    const singleTerm = pq.terms.length === 1;
    const phraseTokens = phraseTokensOf(pq.allTokens);
    const phrase = singleTerm
      ? allWords
      : (allWords.size && phraseTokens.length >= 2
        ? rowsOf(`{title abstract keywords} : (${phraseExpr(phraseTokens)})`)
        : EMPTY_ROW_SET);
    const inTitle = allWords.size ? rowsOf(`{title} : (${all})`) : EMPTY_ROW_SET;
    const inKeywords = allWords.size ? rowsOf(`{keywords} : (${all})`) : EMPTY_ROW_SET;
    const inAbstract = allWords.size ? rowsOf(`{abstract} : (${all})`) : EMPTY_ROW_SET;
    const inTopics = allWords.size ? rowsOf(`{concepts} : (${all})`) : EMPTY_ROW_SET;
    const titleKeywords = !allWords.size
      ? EMPTY_ROW_SET
      : singleTerm
        ? new Set([...inTitle, ...inKeywords])
        : rowsOf(`{title keywords} : (${all})`);
    const pinned = pq.allTokens.length >= 4 && inTitle.size ? rowsOf(`{title} : ${quote(pq.allTokens)}`) : EMPTY_ROW_SET;

    // Meaning: embed query + score int8 vectors off the event loop in searchWorker; fall back to lexical FTS if unavailable.
    let qv: Float32Array | null = null;
    try {
      qv = queryEmbedderOverride ? await queryEmbedderOverride(pq.denseText) : await embedQuery(pq.denseText);
    } catch (error) {
      console.warn('Query embedder unavailable; falling back to keyword search:', error instanceof Error ? error.message : error);
    }
    if (databaseGeneration() !== activeGen && allowRetry) {
      return runAnalysis(rawQuery, false);
    }

    const { n, hasVec } = idx;
    const dense = qv
      ? await workerScoreIndex(idx, qv)
      : { scores: new Float32Array(n).fill(-1), best: -1, mean: 0, std: 0, count: 0 };
    if (databaseGeneration() !== activeGen && allowRetry) {
      return runAnalysis(rawQuery, false);
    }
    const { scores, best, mean: denseMean, std: denseStd, count: denseCount } = dense;
    const useZGate = Boolean(qv) && denseCount >= Z_RULES.minCorpus && denseStd > Z_RULES.minStd;
    const zBest = useZGate ? (best - denseMean) / denseStd : 0;

    const matched: { i: number; m: Match }[] = [];
    let hasMeaningOnly = false;
    for (let i = 0; i < n; i++) {
      const row = i + 1;
      const isPinned = pinned.has(row);
      const hasPhrase = phrase.has(row);
      const hasTitleKw = titleKeywords.has(row);
      const hasAll = allWords.has(row);
      const hasScore = Boolean(qv) && hasVec[i] === 1 && denseCount > 0;

      let meaningHit = false;
      let phrasePass = false;
      let titleKwPass = false;
      let allWordsPass = false;

      if (!qv) {
        // Offline lexical-only mode: no meaning matches, all exact lexical matches accepted.
        phrasePass = hasPhrase;
        titleKwPass = hasTitleKw;
        allWordsPass = hasAll;
      } else if (hasScore) {
        if (useZGate) {
          const z = (scores[i] - denseMean) / denseStd;
          const zGap = zBest - z;
          meaningHit = zBest >= Z_RULES.meaningZFloor && best >= Z_RULES.meaningRawFloor && zGap <= Z_RULES.meaningZGap;
          phrasePass = hasPhrase && zGap <= Z_RULES.phraseZGap;
          titleKwPass = hasTitleKw && zGap <= Z_RULES.titleKeywordsZGap;
          allWordsPass = hasAll && zGap <= Z_RULES.allWordsZGap;
        } else {
          const gap = best - scores[i];
          meaningHit = best >= RAW_RULES.meaningFloor && gap <= RAW_RULES.meaningGap;
          phrasePass = hasPhrase && gap <= RAW_RULES.phraseGap;
          titleKwPass = hasTitleKw && gap <= RAW_RULES.titleKeywordsGap;
          allWordsPass = hasAll && gap <= RAW_RULES.allWordsGap;
        }
      } else {
        // Paper lacks an embedding while dense search is active: never bypass allWords with a fake gap = 0,
        // and never mark as meaning-matched; only strong lexical matches (pinned, phrase, title/keywords) pass.
        phrasePass = hasPhrase;
        titleKwPass = hasTitleKw;
        allWordsPass = false;
      }

      const lexicalHit = isPinned || phrasePass || titleKwPass || allWordsPass;
      if (!lexicalHit && !meaningHit) continue;

      const reasons: string[] = [];
      if (inTitle.has(row)) reasons.push('title');
      if (inKeywords.has(row)) reasons.push('keywords');
      if (inAbstract.has(row)) reasons.push('abstract');
      if (inTopics.has(row)) reasons.push('topics');
      if (!reasons.length && lexicalHit) reasons.push('text');

      const meaningOnly = Boolean(qv) && meaningHit && !lexicalHit;
      if (meaningOnly) hasMeaningOnly = true;
      matched.push({ i, m: { row, reasons, meaning: meaningOnly, pinned: isPinned } });
    }

    // Only run the broad OR BM25 query when multi-term meaning-only hits exist that lack an AND BM25 rank.
    if (hasMeaningOnly && !singleTerm) {
      const anyExpr = pq.terms.map(termExpr).join(' OR ');
      const baseOffset = bm25Rank.size;
      try {
        const orRows = db.prepare(
          'SELECT rowid AS r FROM paper_search WHERE paper_search MATCH ? ORDER BY bm25(paper_search, 4.0, 1.0, 2.0, 1.0) LIMIT 2000',
        ).all(anyExpr) as { r: number }[];
        let nextRank = baseOffset;
        for (const x of orRows) {
          if (!bm25Rank.has(x.r)) bm25Rank.set(x.r, nextRank++);
        }
      } catch (error) {
        if (!malformed(error)) throw error;
      }
    }

    // Order: pinned titles first, then reciprocal rank fusion of dense and lexical rankings (or lexical rank when offline).
    const byDense = [...matched].sort((a, b) => scores[b.i] - scores[a.i]);
    const denseRank = new Map(byDense.map((x, r) => [x.i, r]));
    const byLex = matched.filter(x => bm25Rank.has(x.m.row)).sort((a, b) => bm25Rank.get(a.m.row)! - bm25Rank.get(b.m.row)!);
    const lexRank = new Map(byLex.map((x, r) => [x.m.row, r]));
    const fused = (x: { i: number; m: Match }) => (qv && hasVec[x.i] ? 1 / (RAW_RULES.rrfK + 1 + denseRank.get(x.i)!) : 0)
      + (lexRank.has(x.m.row) ? 1 / (RAW_RULES.rrfK + 1 + lexRank.get(x.m.row)!) : 0);
    matched.sort((a, b) => Number(b.m.pinned) - Number(a.m.pinned) || fused(b) - fused(a) || a.m.row - b.m.row);

    const result: Analysis = { terms: pq.terms, expansions: pq.expansions, matches: matched.map(x => x.m), bestScore: best, papers: idx.papers };
    if (qv && databaseGeneration() === activeGen) analysisCache.set(key, result);
    return result;
  })().finally(() => {
    if (inFlightAnalyses.get(flightKey) === promise) inFlightAnalyses.delete(flightKey);
  });

  inFlightAnalyses.set(flightKey, promise);
  return promise;
}

export interface SearchFilters { startYear?: number; endYear?: number; topics?: string[]; venues?: string[]; platforms?: string[]; locations?: string[] }

export function applyFilters(a: Analysis, f: SearchFilters): Match[] {
  const papers = a.papers ?? loadIndex().papers;
  // Any of the plain values, or all the parts of a compound one such as "a+b".
  const matches = (wanted: string[] | undefined, have: readonly string[]) => !wanted?.length
    || wanted.some(w => {
      if (!w.includes('+')) return have.includes(w);
      const parts = w.split('+').map(part => part.trim()).filter(Boolean);
      return parts.length > 0 && parts.every(part => have.includes(part));
    });
  const venues = f.venues?.length ? new Set(f.venues) : null;
  const locFilter = f.locations?.length ? locationPaperMask(f.locations) : null;
  return a.matches.filter(m => {
    const p = papers[m.row - 1];
    if (!p) return false;
    if (f.startYear !== undefined && (p.year ?? 0) < f.startYear) return false;
    if (f.endYear !== undefined && (p.year ?? 9999) > f.endYear) return false;
    if (venues && !(p.venue_id && venues.has(p.venue_id))) return false;
    if (locFilter) {
      const bitIdx = locFilter.idx.paperIndex.get(p.paper_id);
      if (bitIdx === undefined || (locFilter.mask[bitIdx >>> 5] & (1 << (bitIdx & 31))) === 0) return false;
    }
    if (!matches(f.topics, p.topics)) return false;
    if (!matches(f.platforms, p.platforms)) return false;
    return true;
  });
}

export const paperAt = (row: number, analysis?: Analysis): PaperMeta | undefined =>
  (analysis?.papers ?? loadIndex().papers)[row - 1];

/**
 * The matching papers for a search, as a JSON array of paper ids, for SQL filters of the form
 * `paper_id IN (SELECT value FROM json_each(?))`. Year/topic/venue filters are left to the caller's query.
 */
export async function paperSetJson(query: string): Promise<string> {
  const a = await analyse(query);
  if (!a.idsJson) a.idsJson = JSON.stringify(a.matches.map(m => paperAt(m.row, a)?.paper_id).filter((id): id is string => Boolean(id)));
  return a.idsJson;
}

export function warmPaperSearch(): void {
  try { loadIndex(); } catch (err) { console.warn('Paper search unavailable:', err instanceof Error ? err.message : err); }
}
