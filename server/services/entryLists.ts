/**
 * The institution and researcher lists (GET /api/entries/institutions, /researchers).
 *
 * Each list has several ways to the same numbers, chosen for speed:
 *   summary    performance_summary, one row per entity and year: no topic, venue, platform or topic-search filter
 *   dimension  performance_summary_dimensions: one venue filter (any number of venues, which never overlap) or one topic
 *   threshold  (institutions) the facts, with the researchers an institution counts filtered by their own contribution
 *   facts      the fact tables, for everything else
 * institutionPath()/researcherPath() pick one; every path must give the same entries for a request it can answer, which
 * tests/server/serverLists.test.ts checks on a built database. Ties on score are ordered by id, so pages never overlap.
 */
import { LRUCache } from 'lru-cache';
import { getDb, onDatabaseChange } from './db';
import { addPaging, ListFilters, MetricMode } from './listFilters';
import { excludePlaceholders, namedAuthorCount, namedCondition } from './placeholders';
import { addFactFilters, authorInstLocationPredicate } from './paperFilters';
import {
  addFactDimensionFilters, factMetricExpression, isCompoundFilter, locationDetails, round9, splitSearchTerms,
} from './utils';

const db = getDb();

const FTS_SCORE_ALPHA = 0.5;

interface InstitutionDbRow {
  institution_id: string;
  institution_name: string;
  location_code: string | null;
  ror: string | null;
  openalex_id: string | null;
  total_fractional_score: number;
  named_total_fractional_score?: number;
  paper_count: number;
  core_faculty_count?: number;
  fts_rank?: number;
}

interface InstitutionThresholdDbRow {
  institution_id: string;
  institution_name: string;
  location_code: string | null;
  ror: string | null;
  openalex_id: string | null;
  paper_count: number;
  core_faculty_count: number;
  af_score: number;
  f_score: number;
  t_score: number;
  named_af_score: number;
  named_f_score: number;
  named_t_score: number;
  fts_rank?: number;
}

export interface InstitutionEntry {
  institution_id: string;
  institution_name: string;
  location_code: string | null;
  ror: string | null;
  openalex_id: string | null;
  total_fractional_score: number;
  named_total_fractional_score?: number;
  average_score: number;
  core_faculty_count: number;
  paper_count: number;
  fts_rank?: number;
  location: string;
  region: string;
}

interface ResearcherDbRow {
  author_id: string;
  author_name: string;
  orcid: string | null;
  openalex_id: string | null;
  total_fractional_score: number;
  paper_count: number;
  max_year: number | null;
  latest_affiliation: string | null;
  location_code: string | null;
  fts_rank?: number;
}

export interface ResearcherEntry extends ResearcherDbRow {
  location: string;
  region: string;
  type: 'researcher';
}

/** Scores are compared and ordered at 9 decimals. The paths add the same shares in different orders (per year, per row),
 * so equal scores can differ in the last digit; unrounded, ties would order by that noise instead of by id, and an
 * entity exactly at a threshold could be in on one path and out on another. */
const r9 = round9;

/** Each metric as a column of each table. */
const SUMMARY_METRIC: Record<MetricMode, string> = {
  none: 'paper_count', adj_frac_count: 'total_fractional_score', frac_count: 'fractional_count', total_count: 'paper_count',
};
const NAMED_SUMMARY_METRIC: Record<MetricMode, string> = {
  none: 'named_paper_count', adj_frac_count: 'named_total_fractional_score', frac_count: 'named_fractional_count', total_count: 'named_paper_count',
};
const DIMENSION_METRIC: Record<MetricMode, string> = {
  none: 'paper_count', adj_frac_count: 'adjusted_fractional_count', frac_count: 'fractional_count', total_count: 'paper_count',
};
const NAMED_DIMENSION_METRIC: Record<MetricMode, string> = {
  none: 'named_paper_count', adj_frac_count: 'named_adjusted_fractional_count', frac_count: 'named_fractional_count', total_count: 'named_paper_count',
};

const distinctResearchersCache = new LRUCache<string, Map<string, number>>({ max: 128, ttl: 30 * 60 * 1000 });
onDatabaseChange(() => {
  distinctResearchersCache.clear();
});

/** The one dimension a request filters on, when its pre-computed rows can be summed: any venues (a paper has one
 * venue), or one plain topic (several topics overlap, since a paper can carry several). */
function summableDimension(f: ListFilters): { type: 'topic' | 'venue'; values: string[] } | undefined {
  if (f.locations.length) return undefined;
  if (f.venues.length && !f.topics.length) return { type: 'venue', values: f.venues };
  if (f.topics.length === 1 && !f.venues.length && !isCompoundFilter(f.topics[0])) return { type: 'topic', values: f.topics };
  return undefined;
}

const yearRange = (column: string, f: ListFilters, params: unknown[]) => {
  let sql = '';
  if (f.startYear !== undefined) { sql += ` AND ${column} >= ?`; params.push(f.startYear); }
  if (f.endYear !== undefined) { sql += ` AND ${column} <= ?`; params.push(f.endYear); }
  return sql;
};

const anyOf = (expression: string, values: string[], params: unknown[]) => {
  params.push(...values);
  return ` AND (${values.map(() => `${expression} = ?`).join(' OR ')})`;
};

/** Diacritic-safe substring filters for <3-char terms via the deterministic SQLite `fold_search()` UDF. */
function shortTermFilters(shortTerms: readonly string[], columns: readonly string[], params: unknown[]): string {
  let sql = '';
  for (const term of shortTerms) {
    sql += ` AND (${columns.map(col => `INSTR(fold_search(${col}), ?) > 0`).join(' OR ')})`;
    for (let i = 0; i < columns.length; i++) params.push(term);
  }
  return sql;
}

function institutionShortColumns(): string[] {
  return ['i.display_name', 'i.ror', 'i.location_code', 'i.search_aliases'];
}

function researcherShortColumns(alias: 'a' | 'auth'): string[] {
  return [`${alias}.name`, `${alias}.orcid`, `${alias}.search_aliases`];
}

const isMalformedFtsError = (error: unknown): boolean => {
  const message = error instanceof Error ? error.message : String(error);
  return /fts5: syntax error|unterminated string|no such column/i.test(message);
};

/** True when the >=3-char FTS query matches at least one row; malformed FTS5 syntax resolves cleanly to false. */
function hasFtsMatches(ftsQuery: string, table: 'institutions_fts' | 'authors_fts'): boolean {
  if (!ftsQuery) return false;
  try {
    return Boolean(db.prepare(`SELECT 1 FROM ${table} WHERE ${table} MATCH ? LIMIT 1`).get(ftsQuery));
  } catch (error) {
    if (isMalformedFtsError(error)) return false;
    throw error;
  }
}

const ftsOrderBy = (rankExpr: string, scoreExpr: string, idExpr: string): string =>
  ` ORDER BY ${r9(`${rankExpr} - ${FTS_SCORE_ALPHA} * log1p(${scoreExpr})`)} ASC, ${idExpr}`;

// ---------- institutions ----------

/**
 * Distinct named researchers per institution under the year and paper filters. The one denominator for Adjusted
 * Average on every path: the pre-computed tables only hold yearly counts, which can't be summed or compared.
 */
function distinctResearchers(f: ListFilters, topics: string[], venues: string[]): Map<string, number> {
  const key = JSON.stringify([f.startYear ?? null, f.endYear ?? null, [...topics].sort(), [...venues].sort()]);
  const cached = distinctResearchersCache.get(key);
  if (cached) return cached;

  let rows: { id: string; n: number }[];
  if (!topics.length && !venues.length) {
    const params: unknown[] = [];
    let sql = "SELECT c.entity_id AS id, COUNT(DISTINCT c.author_id) AS n FROM performance_summary_contributors c WHERE c.entity_type = 'institution'";
    sql += yearRange('c.year', f, params);
    rows = db.prepare(`${sql} GROUP BY c.entity_id`).all(...params) as { id: string; n: number }[];
  } else if (topics.length === 1 && !venues.length && !isCompoundFilter(topics[0])) {
    const params: unknown[] = [topics[0]];
    let sql = `SELECT a2i.institution_id AS id, ${namedAuthorCount('a2i.author_id')} AS n
      FROM paper_topics pt JOIN author_institution_paper_facts a2i ON a2i.paper_id = pt.paper_id
      WHERE pt.topic_id = ?`;
    sql += yearRange('a2i.year', f, params);
    rows = db.prepare(`${sql} GROUP BY a2i.institution_id`).all(...params) as { id: string; n: number }[];
  } else {
    const params: unknown[] = [];
    let sql = `SELECT a2i.institution_id AS id, ${namedAuthorCount('a2i.author_id')} AS n FROM author_institution_paper_facts a2i WHERE 1=1`;
    sql += yearRange('a2i.year', f, params);
    sql = addFactDimensionFilters(sql, params, topics, venues, 'a2i');
    rows = db.prepare(`${sql} GROUP BY a2i.institution_id`).all(...params) as { id: string; n: number }[];
  }
  const map = new Map(rows.map(r => [r.id, r.n]));
  distinctResearchersCache.set(key, map);
  return map;
}

const institutionEntry = (r: InstitutionDbRow & { core_faculty_count: number }): InstitutionEntry => {
  const namedScore = r.named_total_fractional_score ?? r.total_fractional_score;
  const average_score = r.core_faculty_count > 0 ? namedScore / r.core_faculty_count : 0;
  return {
    ...r,
    average_score,
    ...locationDetails(r.location_code),
  };
};

function institutionsFromSummary(f: ListFilters): InstitutionEntry[] {
  const metric = SUMMARY_METRIC[f.metricMode];
  const namedMetric = NAMED_SUMMARY_METRIC[f.metricMode];
  const { ftsQuery, shortTerms } = splitSearchTerms(f.search);
  const useFts = Boolean(ftsQuery);
  if (useFts && !hasFtsMatches(ftsQuery, 'institutions_fts')) return [];
  const params: unknown[] = [];
  const columns = `s.entity_id AS institution_id, MAX(i.display_name) AS institution_name, MAX(i.location_code) AS location_code,
      MAX(i.ror) AS ror, MAX(i.openalex_id) AS openalex_id, SUM(s.${metric}) AS total_fractional_score,
      SUM(s.${namedMetric}) AS named_total_fractional_score, SUM(s.paper_count) AS paper_count`;
  let sql = useFts
    ? `WITH fts_hits(id, rank) AS (SELECT inst_id, MIN(rank) FROM institutions_fts WHERE institutions_fts MATCH ? GROUP BY inst_id)
       SELECT ${columns}, MIN(fts.rank) AS fts_rank FROM fts_hits fts JOIN performance_summary s ON s.entity_id = fts.id
       LEFT JOIN institutions i ON i.inst_id = s.entity_id WHERE s.entity_type = 'institution'`
    : `SELECT ${columns} FROM performance_summary s LEFT JOIN institutions i ON i.inst_id = s.entity_id WHERE s.entity_type = 'institution'`;
  if (useFts) params.push(ftsQuery);
  sql += shortTermFilters(shortTerms, institutionShortColumns(), params);
  if (f.locations.length) sql += anyOf("UPPER(COALESCE(i.location_code, ''))", f.locations, params);
  sql += yearRange('s.year', f, params);
  sql += " GROUP BY s.entity_id HAVING MAX(i.display_name) IS NOT NULL AND TRIM(MAX(i.display_name)) <> ''";
  if (f.institutionalThreshold !== undefined) { sql += ` AND ${r9(`SUM(s.${metric})`)} >= ?`; params.push(f.institutionalThreshold); }
  if (f.averageThreshold !== undefined) {
    sql += ` AND ROUND(CAST(SUM(s.${namedMetric}) AS REAL) / NULLIF((
        SELECT COUNT(DISTINCT c.author_id) FROM performance_summary_contributors c
        WHERE c.entity_type = 'institution' AND c.entity_id = s.entity_id${yearRange('c.year', f, params)}), 0), 9) >= ?`;
    params.push(f.averageThreshold);
  }
  sql += useFts
    ? ftsOrderBy('MIN(fts.rank)', `SUM(s.${metric})`, 's.entity_id')
    : ` ORDER BY ${r9(`SUM(s.${metric})`)} DESC, s.entity_id`;
  const rows = db.prepare(addPaging(sql, params, f)).all(...params) as InstitutionDbRow[];
  if (!rows.length) return [];
  const researchers = distinctResearchers(f, [], []);
  return rows.map(r => institutionEntry({ ...r, core_faculty_count: researchers.get(r.institution_id) ?? 0 }));
}

function institutionsFromDimension(f: ListFilters): InstitutionEntry[] {
  const dimension = summableDimension(f)!;
  const metric = DIMENSION_METRIC[f.metricMode];
  const namedMetric = NAMED_DIMENSION_METRIC[f.metricMode];
  const params: unknown[] = [dimension.type, ...dimension.values];
  let sql = `
    SELECT d.entity_id AS institution_id, MAX(i.display_name) AS institution_name, MAX(i.location_code) AS location_code,
      MAX(i.ror) AS ror, MAX(i.openalex_id) AS openalex_id, SUM(d.${metric}) AS total_fractional_score,
      SUM(d.${namedMetric}) AS named_total_fractional_score, SUM(d.paper_count) AS paper_count
    FROM performance_summary_dimensions d LEFT JOIN institutions i ON i.inst_id = d.entity_id
    WHERE d.entity_type = 'institution' AND d.dimension_type = ? AND d.dimension_value IN (${dimension.values.map(() => '?').join(',')})`;
  sql += yearRange('d.year', f, params);
  sql += " GROUP BY d.entity_id HAVING MAX(i.display_name) IS NOT NULL AND TRIM(MAX(i.display_name)) <> ''";
  if (f.institutionalThreshold !== undefined) { sql += ` AND ${r9(`SUM(d.${metric})`)} >= ?`; params.push(f.institutionalThreshold); }
  sql += ` ORDER BY ${r9(`SUM(d.${metric})`)} DESC, d.entity_id`;
  const rows = db.prepare(addPaging(sql, params, f)).all(...params) as InstitutionDbRow[];
  if (!rows.length) return [];
  const researchers = distinctResearchers(f, f.topics, f.venues);
  return rows.map(r => institutionEntry({ ...r, core_faculty_count: researchers.get(r.institution_id) ?? 0 }));
}

/** The facts each path below starts from: one row per author, institution and paper under the filters. */
function institutionFactFilters(f: ListFilters, shortTerms: readonly string[], params: unknown[]): string {
  let sql = shortTermFilters(shortTerms, institutionShortColumns(), params);
  return addFactFilters(sql, params, f, 'a2i', authorInstLocationPredicate('a2i', f.locations));
}

function namedFactMetricExpression(metricMode: MetricMode, alias: string): string {
  const isNamed = namedCondition(`${alias}.author_id`);
  switch (metricMode) {
    case 'adj_frac_count':
      return `COALESCE(SUM(CASE WHEN ${isNamed} THEN ${alias}.adjusted_fractional_share ELSE 0.0 END), 0.0)`;
    case 'frac_count':
      return `COALESCE(SUM(CASE WHEN ${isNamed} THEN ${alias}.fractional_share ELSE 0.0 END), 0.0)`;
    case 'total_count':
    case 'none':
    default:
      return `COUNT(DISTINCT CASE WHEN ${isNamed} THEN ${alias}.paper_id END)`;
  }
}

/** With thresholds: when individual_threshold is set, only named researchers meeting it qualify; average_threshold
 * always compares aligned named credit / named faculty count (never inflated by placeholders). */
function institutionsWithThresholds(f: ListFilters): InstitutionEntry[] {
  const { ftsQuery, shortTerms } = splitSearchTerms(f.search);
  const useFts = Boolean(ftsQuery);
  if (useFts && !hasFtsMatches(ftsQuery, 'institutions_fts')) return [];
  const contribution = f.metricMode === 'adj_frac_count' ? 'af_score' : f.metricMode === 'frac_count' ? 'f_score' : 't_score';
  const namedContribution = f.metricMode === 'adj_frac_count' ? 'named_af_score' : f.metricMode === 'frac_count' ? 'named_f_score' : 'named_t_score';
  // Aggregates are spelled out wherever they are compared: a bare af_score would also name the column being summed.
  const total = { af_score: 'SUM(r.af_score)', f_score: 'SUM(r.f_score)', t_score: 'COUNT(DISTINCT r.paper_id)' }[contribution];
  const isNamed = namedCondition('r.author_id');
  const namedTotal = {
    named_af_score: `COALESCE(SUM(CASE WHEN ${isNamed} THEN r.af_score ELSE 0.0 END), 0.0)`,
    named_f_score: `COALESCE(SUM(CASE WHEN ${isNamed} THEN r.f_score ELSE 0.0 END), 0.0)`,
    named_t_score: `COUNT(DISTINCT CASE WHEN ${isNamed} THEN r.paper_id END)`,
  }[namedContribution];
  const own = { af_score: 'SUM(rel.af_score)', f_score: 'SUM(rel.f_score)', t_score: 'SUM(rel.t_score)' }[contribution];
  const params: unknown[] = [];
  const ftsCte = useFts
    ? 'fts_hits(id, rank) AS (SELECT inst_id, MIN(rank) FROM institutions_fts WHERE institutions_fts MATCH ? GROUP BY inst_id),'
    : '';
  if (useFts) params.push(ftsQuery);
  const ftsJoin = useFts ? ' JOIN fts_hits fts ON fts.id = a2i.institution_id' : '';
  const ftsSelect = useFts ? ', MIN(r.fts_rank) AS fts_rank' : '';
  let sql = `
    WITH ${ftsCte}
    relationships AS (
      SELECT a2i.institution_id, a2i.author_id, a2i.paper_id, a2i.year, a2i.adjusted_fractional_share AS af_score,
        a2i.fractional_share AS f_score, 1.0 AS t_score, MAX(i.display_name) AS institution_name,
        MAX(COALESCE(i.location_code, a2i.location_code)) AS location_code, MAX(i.ror) AS ror, MAX(i.openalex_id) AS openalex_id
        ${useFts ? ', MIN(fts.rank) AS fts_rank' : ''}
      FROM author_institution_paper_facts a2i${ftsJoin} LEFT JOIN institutions i ON i.inst_id = a2i.institution_id
      WHERE 1=1${institutionFactFilters(f, shortTerms, params)}
      GROUP BY a2i.institution_id, a2i.author_id, a2i.paper_id
    ),
    qualified AS (
      SELECT rel.institution_id, rel.author_id FROM relationships rel
      WHERE 1=1${f.individualThreshold !== undefined ? excludePlaceholders('rel.author_id') : ''}
      GROUP BY rel.institution_id, rel.author_id
      HAVING 1=1`;
  if (f.individualThreshold !== undefined) { sql += ` AND ${r9(own)} >= ?`; params.push(f.individualThreshold); }
  sql += `
    )
    SELECT r.institution_id, MAX(r.institution_name) AS institution_name, MAX(r.location_code) AS location_code,
      MAX(r.ror) AS ror, MAX(r.openalex_id) AS openalex_id, COUNT(DISTINCT r.paper_id) AS paper_count,
      ${namedAuthorCount('r.author_id')} AS core_faculty_count,
      SUM(r.af_score) AS af_score, SUM(r.f_score) AS f_score, COUNT(DISTINCT r.paper_id) AS t_score,
      COALESCE(SUM(CASE WHEN ${isNamed} THEN r.af_score ELSE 0.0 END), 0.0) AS named_af_score,
      COALESCE(SUM(CASE WHEN ${isNamed} THEN r.f_score ELSE 0.0 END), 0.0) AS named_f_score,
      COUNT(DISTINCT CASE WHEN ${isNamed} THEN r.paper_id END) AS named_t_score${ftsSelect}
    FROM relationships r JOIN qualified q ON q.institution_id = r.institution_id AND q.author_id = r.author_id
    GROUP BY r.institution_id
    HAVING MAX(r.institution_name) IS NOT NULL AND TRIM(MAX(r.institution_name)) <> ''`;
  if (f.institutionalThreshold !== undefined) { sql += ` AND ${r9(total)} >= ?`; params.push(f.institutionalThreshold); }
  if (f.averageThreshold !== undefined) {
    sql += ` AND ${r9(`CAST(${namedTotal} AS REAL) / NULLIF(${namedAuthorCount('r.author_id')}, 0)`)} >= ?`;
    params.push(f.averageThreshold);
  }
  sql += useFts
    ? ftsOrderBy('MIN(r.fts_rank)', total, 'r.institution_id')
    : ` ORDER BY ${r9(total)} DESC, r.institution_id`;
  const rows = db.prepare(addPaging(sql, params, f)).all(...params) as InstitutionThresholdDbRow[];
  return rows.map(row => institutionEntry({
    institution_id: row.institution_id, institution_name: row.institution_name, location_code: row.location_code,
    ror: row.ror, openalex_id: row.openalex_id, total_fractional_score: row[contribution],
    named_total_fractional_score: row[namedContribution],
    core_faculty_count: row.core_faculty_count, paper_count: row.paper_count,
    ...(row.fts_rank !== undefined ? { fts_rank: row.fts_rank } : {}),
  }));
}

function institutionsFromFacts(f: ListFilters): InstitutionEntry[] {
  const { ftsQuery, shortTerms } = splitSearchTerms(f.search);
  const useFts = Boolean(ftsQuery);
  if (useFts && !hasFtsMatches(ftsQuery, 'institutions_fts')) return [];
  const params: unknown[] = [];
  const metricExpr = factMetricExpression(f.metricMode, 'a2i', true);
  const namedExpr = namedFactMetricExpression(f.metricMode, 'a2i');
  const ftsCte = useFts
    ? 'WITH fts_hits(id, rank) AS (SELECT inst_id, MIN(rank) FROM institutions_fts WHERE institutions_fts MATCH ? GROUP BY inst_id) '
    : '';
  if (useFts) params.push(ftsQuery);
  const ftsJoin = useFts ? ' JOIN fts_hits fts ON fts.id = a2i.institution_id' : '';
  const ftsSelect = useFts ? ', MIN(fts.rank) AS fts_rank' : '';
  const orderSql = useFts
    ? ftsOrderBy('MIN(fts.rank)', metricExpr, 'a2i.institution_id')
    : ` ORDER BY ${r9(metricExpr)} DESC, a2i.institution_id`;
  const sql = `
    ${ftsCte}SELECT a2i.institution_id AS institution_id, MAX(i.display_name) AS institution_name,
      MAX(COALESCE(i.location_code, a2i.location_code)) AS location_code, MAX(i.ror) AS ror, MAX(i.openalex_id) AS openalex_id,
      ${metricExpr} AS total_fractional_score,
      ${namedExpr} AS named_total_fractional_score,
      ${namedAuthorCount('a2i.author_id')} AS core_faculty_count, COUNT(DISTINCT a2i.paper_id) AS paper_count${ftsSelect}
    FROM author_institution_paper_facts a2i${ftsJoin} LEFT JOIN institutions i ON i.inst_id = a2i.institution_id
    WHERE 1=1${institutionFactFilters(f, shortTerms, params)}
    GROUP BY a2i.institution_id HAVING MAX(i.display_name) IS NOT NULL AND TRIM(MAX(i.display_name)) <> ''${orderSql}`;
  return (db.prepare(addPaging(sql, params, f)).all(...params) as Array<InstitutionDbRow & { core_faculty_count: number }>)
    .map(institutionEntry);
}

export const institutionPaths = {
  summary: institutionsFromSummary,
  dimension: institutionsFromDimension,
  threshold: institutionsWithThresholds,
  facts: institutionsFromFacts,
};
export type InstitutionPath = keyof typeof institutionPaths;

export function institutionPath(f: ListFilters): InstitutionPath {
  const thresholds = f.individualThreshold !== undefined || f.institutionalThreshold !== undefined || f.averageThreshold !== undefined;
  if (!f.topics.length && !f.venues.length && !f.platforms.length && !f.paperSet
      && f.individualThreshold === undefined) {
    return 'summary';
  }
  if (summableDimension(f) && !f.paperSet && !f.platforms.length && !f.search &&
      f.averageThreshold === undefined && f.individualThreshold === undefined) {
    return 'dimension';
  }
  return thresholds ? 'threshold' : 'facts';
}

export const institutionList = (f: ListFilters): InstitutionEntry[] => institutionPaths[institutionPath(f)](f);

// ---------- researchers ----------

const researcherEntry = (r: ResearcherDbRow): ResearcherEntry => ({ ...r, ...locationDetails(r.location_code), type: 'researcher' });

function researchersFromSummary(f: ListFilters): ResearcherEntry[] {
  const metric = SUMMARY_METRIC[f.metricMode];
  const { ftsQuery, shortTerms } = splitSearchTerms(f.search);
  const useFts = Boolean(ftsQuery);
  if (useFts && !hasFtsMatches(ftsQuery, 'authors_fts')) return [];
  const params: unknown[] = [];
  const columns = `s.entity_id AS author_id, MAX(a.name) AS author_name, MAX(a.orcid) AS orcid, MAX(a.author_id) AS openalex_id,
      SUM(s.${metric}) AS total_fractional_score, SUM(s.paper_count) AS paper_count, MAX(s.year) AS max_year,
      MAX(a.latest_affiliation) AS latest_affiliation, MAX(a.latest_location_code) AS location_code`;
  let sql = useFts
    ? `WITH fts_hits(id, rank) AS (SELECT author_id, MIN(rank) FROM authors_fts WHERE authors_fts MATCH ? GROUP BY author_id)
       SELECT ${columns}, MIN(fts.rank) AS fts_rank FROM fts_hits fts JOIN performance_summary s ON s.entity_id = fts.id
       LEFT JOIN authors a ON a.author_id = s.entity_id WHERE s.entity_type = 'researcher'`
    : `SELECT ${columns} FROM performance_summary s LEFT JOIN authors a ON a.author_id = s.entity_id WHERE s.entity_type = 'researcher'`;
  if (useFts) params.push(ftsQuery);
  sql += shortTermFilters(shortTerms, researcherShortColumns('a'), params);
  sql += yearRange('s.year', f, params);
  if (f.locations.length) sql += anyOf("UPPER(COALESCE(a.latest_location_code, ''))", f.locations, params);
  sql += " GROUP BY s.entity_id HAVING MAX(a.name) IS NOT NULL AND TRIM(MAX(a.name)) <> ''";
  if (f.individualThreshold !== undefined) { sql += ` AND ${r9(`SUM(s.${metric})`)} >= ?`; params.push(f.individualThreshold); }
  sql += useFts
    ? ftsOrderBy('MIN(fts.rank)', `SUM(s.${metric})`, 's.entity_id')
    : ` ORDER BY ${r9(`SUM(s.${metric})`)} DESC, s.entity_id`;
  return (db.prepare(addPaging(sql, params, f)).all(...params) as ResearcherDbRow[]).map(researcherEntry);
}

function researchersFromDimension(f: ListFilters): ResearcherEntry[] {
  const dimension = summableDimension(f)!;
  const metric = DIMENSION_METRIC[f.metricMode];
  const params: unknown[] = [dimension.type, ...dimension.values];
  let sql = `
    SELECT d.entity_id AS author_id, MAX(a.name) AS author_name, MAX(a.orcid) AS orcid, MAX(a.author_id) AS openalex_id,
      SUM(d.${metric}) AS total_fractional_score, SUM(d.paper_count) AS paper_count, MAX(d.year) AS max_year,
      MAX(a.latest_affiliation) AS latest_affiliation, MAX(a.latest_location_code) AS location_code
    FROM performance_summary_dimensions d LEFT JOIN authors a ON a.author_id = d.entity_id
    WHERE d.entity_type = 'researcher' AND d.dimension_type = ? AND d.dimension_value IN (${dimension.values.map(() => '?').join(',')})`;
  sql += yearRange('d.year', f, params);
  sql += " GROUP BY d.entity_id HAVING MAX(a.name) IS NOT NULL AND TRIM(MAX(a.name)) <> ''";
  if (f.individualThreshold !== undefined) { sql += ` AND ${r9(`SUM(d.${metric})`)} >= ?`; params.push(f.individualThreshold); }
  sql += ` ORDER BY ${r9(`SUM(d.${metric})`)} DESC, d.entity_id`;
  return (db.prepare(addPaging(sql, params, f)).all(...params) as ResearcherDbRow[]).map(researcherEntry);
}

/** One row per researcher and paper, so a share counts once however many affiliations they list, and papers with no
 * affiliation still count. "None" orders by paper count, matching Total. */
function researchersFromFacts(f: ListFilters): ResearcherEntry[] {
  const { ftsQuery, shortTerms } = splitSearchTerms(f.search);
  const useFts = Boolean(ftsQuery);
  if (useFts && !hasFtsMatches(ftsQuery, 'authors_fts')) return [];
  const score = f.metricMode === 'frac_count' || f.metricMode === 'adj_frac_count'
    ? 'SUM(apf.fractional_share)'
    : 'COUNT(*)';
  const params: unknown[] = [];
  const ftsCte = useFts
    ? 'WITH fts_hits(id, rank) AS (SELECT author_id, MIN(rank) FROM authors_fts WHERE authors_fts MATCH ? GROUP BY author_id) '
    : '';
  if (useFts) params.push(ftsQuery);
  const ftsJoin = useFts ? ' JOIN fts_hits fts ON fts.id = apf.author_id' : '';
  const ftsSelect = useFts ? ', MIN(fts.rank) AS fts_rank' : '';
  let sql = `
    ${ftsCte}SELECT apf.author_id AS author_id, MAX(auth.name) AS author_name, MAX(auth.orcid) AS orcid, MAX(auth.author_id) AS openalex_id,
      ${score} AS total_fractional_score, COUNT(*) AS paper_count, MAX(f.year) AS max_year,
      MAX(auth.latest_affiliation) AS latest_affiliation, MAX(auth.latest_location_code) AS location_code${ftsSelect}
    FROM author_paper_facts apf${ftsJoin} JOIN paper_facts f ON f.paper_id = apf.paper_id JOIN authors auth ON auth.author_id = apf.author_id
    WHERE 1=1${excludePlaceholders('apf.author_id')}`;
  sql += shortTermFilters(shortTerms, researcherShortColumns('auth'), params);
  sql = addFactFilters(sql, params, f, 'f', "UPPER(COALESCE(auth.latest_location_code, ''))");
  sql += " GROUP BY apf.author_id HAVING MAX(auth.name) IS NOT NULL AND TRIM(MAX(auth.name)) <> ''";
  if (f.individualThreshold !== undefined) { sql += ` AND ${r9(score)} >= ?`; params.push(f.individualThreshold); }
  sql += useFts
    ? ftsOrderBy('MIN(fts.rank)', score, 'apf.author_id')
    : ` ORDER BY ${r9(score)} DESC, apf.author_id`;
  return (db.prepare(addPaging(sql, params, f)).all(...params) as ResearcherDbRow[]).map(researcherEntry);
}

export const researcherPaths = {
  summary: researchersFromSummary,
  dimension: researchersFromDimension,
  facts: researchersFromFacts,
};
export type ResearcherPath = keyof typeof researcherPaths;

export function researcherPath(f: ListFilters): ResearcherPath {
  if (!f.topics.length && !f.venues.length && !f.platforms.length && !f.paperSet) return 'summary';
  if (summableDimension(f) && !f.paperSet && !f.platforms.length && !f.search) return 'dimension';
  return 'facts';
}

export const researcherList = (f: ListFilters): ResearcherEntry[] => researcherPaths[researcherPath(f)](f);
