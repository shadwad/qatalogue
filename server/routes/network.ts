import express from 'express';
import { createHash } from 'crypto';
import { LRUCache } from 'lru-cache';
import { getDb, onDatabaseChange } from '../services/db';
import {
  MAX_COMPOUND_PARTS,
  normalizeVenueFilters,
  addFactDimensionFilters,
  readPaperQuery,
  addPaperSetFilter,
  queryNumber,
  queryThreshold,
  round9,
  validMetricModes,
  InputError,
  sendError,
} from '../services/utils';
import type { MetricMode } from '../services/listFilters';
import { paperSetJson } from '../services/paperSearch';
import { encodeJsonResponseAsync, sendEncodedJsonAsync, type CachedResponse } from '../services/cache';
import { excludePlaceholders } from '../services/placeholders';
import { getAffiliationsByPaper, getPaperInstShares } from '../services/statsData';

/**
 * POST /api/network
 * Body: { view: 'researcher' | 'institution', ids: string[], start_year?, end_year?, topics?: string[], venues?: string[], platforms?: string[],
 *         paper_query?: string }   (topic search: only papers matching it count as shared papers)
 * Returns co-authorship edges among `ids` only:
 *   { edges: [{ source, target, papers, weight }], positions?: { [id]: [lat, lng, precision, city] } }
 * `positions` is included for the institution view only (Map layout).
 *
 * Paper-conserving fractional edge weights (total edge weight per multi-party paper = 1.0):
 *   - Researchers:  w_ij = 2 / (k * (k - 1)), where k is canonical authors on the paper.
 *   - Institutions: w_ij = 2 * s_i * s_j / (1 - Σ_r s_r^2), where s_i is institution i's normalized
 *     adjusted fractional share on the paper (reduces to 2 / (m * (m - 1)) when all m institutions have equal share).
 */

const router = express.Router();
const db = getDb();

const NETWORK_MAX_IDS = { researcher: 1000, institution: 500 } as const;
const MAX_BODY_ITEM_LENGTH = 300;

const networkCache = new LRUCache<string, CachedResponse>({
  max: 200,
  maxSize: 32 * 1024 * 1024,
  sizeCalculation: v => v.body.byteLength + 128,
  ttl: 15 * 60 * 1000,
});
onDatabaseChange(() => networkCache.clear());

function readBodyStringList(value: unknown, name: string, maxItems?: number, checkCompound = false): string[] {
  if (value === undefined || value === null) return [];
  if (!Array.isArray(value)) throw new InputError(`${name} must be an array of strings`);
  const out = value.map(item => {
    if (typeof item !== 'string') throw new InputError(`${name} must contain only strings`);
    const trimmed = item.trim();
    if (trimmed.length > MAX_BODY_ITEM_LENGTH) {
      throw new InputError(`${name} values must be at most ${MAX_BODY_ITEM_LENGTH} characters`);
    }
    return trimmed;
  }).filter(Boolean);
  if (maxItems !== undefined && out.length > maxItems) {
    throw new InputError(`At most ${maxItems} values allowed for ${name}`);
  }
  if (checkCompound) {
    for (const item of out) {
      if (item.includes('+')) {
        const parts = item.split('+').map(part => part.trim()).filter(Boolean);
        if (parts.length > MAX_COMPOUND_PARTS) {
          throw new InputError(`At most ${MAX_COMPOUND_PARTS} parts allowed in a compound filter`);
        }
      }
    }
  }
  return out;
}

const asYear = (v: unknown, name: string): number | undefined =>
  v === undefined || v === null ? undefined : queryNumber(v, name, 1900, 2100);

type Edge = { source: string; target: string; papers: number; weight: number };
type Position = [lat: number, lng: number, precision: 'city' | 'location', city: string | null];

// Coordinates for the institution Map layout (table built by pipeline/scripts/build_geo.py).
function institutionPositions(ids: string[]): Record<string, Position> {
  const rows = db.prepare(`
    WITH ids AS (SELECT value AS id FROM json_each(?))
    SELECT g.inst_id, g.lat, g.lng, g.precision, g.city
    FROM ids JOIN institution_geo g ON g.inst_id = ids.id
  `).all(JSON.stringify(ids)) as { inst_id: string; lat: number; lng: number; precision: 'city' | 'location'; city: string | null }[];
  return Object.fromEntries(rows.map(r => [r.inst_id, [r.lat, r.lng, r.precision, r.city]]));
}

function researcherEdges(ids: string[], startYear: number | undefined, endYear: number | undefined, topics: string[], venues: string[], paperSet: string | null, platforms: string[]): Edge[] {
  const params: unknown[] = [JSON.stringify(ids)];
  let filters = '';
  if (startYear !== undefined) { filters += ' AND p.year >= ?'; params.push(startYear); }
  if (endYear !== undefined) { filters += ' AND p.year <= ?'; params.push(endYear); }
  filters = addFactDimensionFilters(filters, params, topics, venues, 'p', platforms);
  filters = addPaperSetFilter(filters, params, paperSet, 'p');

  const rows = db.prepare(`
    WITH ids AS (SELECT value AS id FROM json_each(?))
    SELECT apf.author_id AS author, apf.paper_id AS paper, apf.canonical_author_count AS k
    FROM ids
    JOIN author_paper_facts apf ON apf.author_id = ids.id
    JOIN paper_facts p ON p.paper_id = apf.paper_id
    WHERE 1=1${excludePlaceholders('apf.author_id')} ${filters}
  `).all(...params) as { author: string; paper: string; k: number }[];

  // Pair co-authors per paper in JS (avoids SQLite self-join temp tables on large consortium papers).
  const byPaper = new Map<string, { k: number; authors: string[] }>();
  for (const { author, paper, k } of rows) {
    const entry = byPaper.get(paper);
    if (entry) {
      entry.authors.push(author);
      if (k > entry.k) entry.k = k;
    } else {
      byPaper.set(paper, { k, authors: [author] });
    }
  }
  const edges = new Map<string, Edge>();
  for (const { k: rawK, authors } of byPaper.values()) {
    if (authors.length < 2) continue;
    const k = Math.max(rawK, authors.length, 2);
    const w = 2 / (k * (k - 1));
    authors.sort();
    for (let i = 0; i < authors.length; i++) {
      for (let j = i + 1; j < authors.length; j++) {
        const key = `${authors[i]}|${authors[j]}`;
        const e = edges.get(key);
        if (e) { e.papers += 1; e.weight += w; }
        else edges.set(key, { source: authors[i], target: authors[j], papers: 1, weight: w });
      }
    }
  }
  return [...edges.values()].sort((a, b) => (a.source < b.source ? -1 : a.source > b.source ? 1 : a.target < b.target ? -1 : a.target > b.target ? 1 : 0));
}

function institutionEdges(
  ids: string[],
  startYear: number | undefined,
  endYear: number | undefined,
  topics: string[],
  venues: string[],
  paperSet: string | null,
  platforms: string[],
  individualThreshold?: number,
  metricMode: MetricMode = 'total_count',
): Edge[] {
  const params: unknown[] = [JSON.stringify(ids)];
  let filters = '';
  if (startYear !== undefined) { filters += ' AND a2i.year >= ?'; params.push(startYear); }
  if (endYear !== undefined) { filters += ' AND a2i.year <= ?'; params.push(endYear); }
  filters = addFactDimensionFilters(filters, params, topics, venues, 'a2i', platforms);
  filters = addPaperSetFilter(filters, params, paperSet, 'a2i');

  let sql: string;
  if (individualThreshold !== undefined && individualThreshold > 0) {
    const ownExpr = metricMode === 'adj_frac_count'
      ? 'SUM(rel.af_score)'
      : metricMode === 'frac_count'
        ? 'SUM(rel.f_score)'
        : 'SUM(rel.t_score)';
    params.push(individualThreshold);
    sql = `
      WITH ids AS (SELECT value AS id FROM json_each(?)),
      relationships AS (
        SELECT a2i.institution_id, a2i.author_id, a2i.paper_id,
          a2i.adjusted_fractional_share AS af_score,
          a2i.fractional_share AS f_score,
          1.0 AS t_score
        FROM ids JOIN author_institution_paper_facts a2i ON a2i.institution_id = ids.id
        WHERE 1=1 ${filters}
        GROUP BY a2i.institution_id, a2i.author_id, a2i.paper_id
      ),
      qualified AS (
        SELECT rel.institution_id, rel.author_id
        FROM relationships rel
        WHERE 1=1${excludePlaceholders('rel.author_id')}
        GROUP BY rel.institution_id, rel.author_id
        HAVING ${round9(ownExpr)} >= ?
      )
      SELECT DISTINCT r.institution_id AS inst, r.paper_id AS paper
      FROM relationships r
      JOIN qualified q ON q.institution_id = r.institution_id AND q.author_id = r.author_id
    `;
  } else {
    sql = `
      WITH ids AS (SELECT value AS id FROM json_each(?))
      SELECT DISTINCT a2i.institution_id AS inst, a2i.paper_id AS paper
      FROM ids JOIN author_institution_paper_facts a2i ON a2i.institution_id = ids.id
      WHERE 1=1 ${filters}
    `;
  }
  const rows = db.prepare(sql).all(...params) as { inst: string; paper: string }[];

  // Pair institutions per paper in JS — far cheaper than a SQL self-join here.
  const byPaper = new Map<string, string[]>();
  for (const { inst, paper } of rows) {
    const list = byPaper.get(paper);
    if (list) list.push(inst); else byPaper.set(paper, [inst]);
  }
  const affiliations = getAffiliationsByPaper();
  const instShares = getPaperInstShares();
  const edges = new Map<string, Edge>();
  for (const [paper, insts] of byPaper) {
    if (insts.length < 2) continue;
    const shareProfile = instShares.get(paper);
    const m = Math.max(affiliations.get(paper)?.institutions ?? insts.length, insts.length, 2);
    const fallbackW = 2 / (m * (m - 1));
    insts.sort();
    for (let i = 0; i < insts.length; i++) {
      for (let j = i + 1; j < insts.length; j++) {
        let w = fallbackW;
        if (shareProfile) {
          const si = shareProfile.shares.get(insts[i]) ?? 0;
          const sj = shareProfile.shares.get(insts[j]) ?? 0;
          w = (2 * si * sj) / shareProfile.denom;
        }
        const key = `${insts[i]}|${insts[j]}`;
        const e = edges.get(key);
        if (e) { e.papers += 1; e.weight += w; }
        else edges.set(key, { source: insts[i], target: insts[j], papers: 1, weight: w });
      }
    }
  }
  return [...edges.values()].sort((a, b) => (a.source < b.source ? -1 : a.source > b.source ? 1 : a.target < b.target ? -1 : a.target > b.target ? 1 : 0));
}

router.post('/', express.json({ limit: '512kb' }), async (req, res) => {
  try {
    if (!req.body || typeof req.body !== 'object' || Array.isArray(req.body)) {
      throw new InputError('Request body must be a JSON object');
    }
    const body = req.body as Record<string, unknown>;
    const view = body.view;
    if (view !== 'researcher' && view !== 'institution') throw new InputError('view must be researcher or institution');
    const ids = [...new Set(readBodyStringList(body.ids, 'ids'))];
    if (ids.length === 0) return res.set('Cache-Control', 'no-cache').json({ edges: [] });
    if (ids.length > NETWORK_MAX_IDS[view]) throw new InputError(`At most ${NETWORK_MAX_IDS[view]} ids allowed for ${view}`);
    const startYear = asYear(body.start_year, 'start_year');
    const endYear = asYear(body.end_year, 'end_year');
    if (startYear !== undefined && endYear !== undefined && startYear > endYear) {
      throw new InputError('start_year must not be greater than end_year');
    }
    let metricMode: MetricMode = 'total_count';
    if (body.metric_mode !== undefined && body.metric_mode !== null) {
      if (typeof body.metric_mode !== 'string' || !validMetricModes.has(body.metric_mode)) {
        throw new InputError('Invalid metric_mode');
      }
      metricMode = body.metric_mode as MetricMode;
    }
    const individualThreshold = body.individual_threshold === undefined || body.individual_threshold === null
      ? undefined
      : queryThreshold(body.individual_threshold, 'individual_threshold');
    const canonicalThreshold = view === 'institution' && metricMode !== 'none' && individualThreshold !== undefined && individualThreshold > 0
      ? individualThreshold
      : null;
    const canonicalMetric = canonicalThreshold !== null ? metricMode : null;
    const topics = readBodyStringList(body.topics, 'topics', 200, true).sort();
    const venues = normalizeVenueFilters(readBodyStringList(body.venues, 'venues', 200)).sort();
    const platforms = readBodyStringList(body.platforms, 'platforms', 200, true).sort();
    const paperQuery = readPaperQuery(body.paper_query);
    const paperSet = paperQuery ? await paperSetJson(paperQuery) : null;

    const key = createHash('sha1')
      .update(JSON.stringify([view, [...ids].sort(), startYear, endYear, topics, venues, platforms, paperSet, canonicalThreshold, canonicalMetric]))
      .digest('hex');
    let payload = networkCache.get(key);
    if (!payload) {
      const edges = view === 'researcher'
        ? researcherEdges(ids, startYear, endYear, topics, venues, paperSet, platforms)
        : institutionEdges(ids, startYear, endYear, topics, venues, paperSet, platforms, canonicalThreshold ?? undefined, metricMode);
      const positions = view === 'institution' ? institutionPositions(ids) : undefined;
      payload = await encodeJsonResponseAsync({ edges, positions });
      networkCache.set(key, payload);
    }
    return await sendEncodedJsonAsync(req, res, payload, 'no-cache');
  } catch (error) {
    sendError(res, error);
  }
});

export default router;
