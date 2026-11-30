/**
 * The filters the list and detail routes read from a query string, parsed and checked in one place: the paper
 * filters (years, topics, platforms, venues, locations, topic search; paperFilters.ts), paging, the metric, the name
 * search and the thresholds. A bad value is an InputError (HTTP 400), found before the topic search runs its model.
 */
import { canonicalCacheKey } from './cache';
import { InputError, queryNumber, queryText, queryThreshold, validMetricModes } from './utils';
import { PaperFilters, readPaperFilters } from './paperFilters';

export const MAX_LIST_LIMIT = 50_000;

/** none and total_count both count distinct papers (Total). */
export type MetricMode = 'none' | 'adj_frac_count' | 'frac_count' | 'total_count';

export interface ListFilters extends PaperFilters {
  limit?: number;
  offset: number;
  metricMode: MetricMode;
  /** The name search box (institution or researcher names), as typed. */
  search?: string;
  individualThreshold?: number;
  institutionalThreshold?: number;
  averageThreshold?: number;
}

export function canonicalListFilterKey(prefix: string, f: ListFilters, extra?: Record<string, unknown>): string {
  return canonicalCacheKey(prefix, {
    startYear: f.startYear ?? null,
    endYear: f.endYear ?? null,
    topics: [...f.topics].sort(),
    platforms: [...f.platforms].sort(),
    venues: [...f.venues].sort(),
    locations: [...f.locations].sort(),
    paperSet: f.paperSet,
    limit: f.limit ?? null,
    offset: f.offset,
    metricMode: f.metricMode,
    search: f.search?.trim().toLowerCase().replace(/\s+/g, ' ') ?? null,
    individualThreshold: f.individualThreshold ?? null,
    institutionalThreshold: f.institutionalThreshold ?? null,
    averageThreshold: f.averageThreshold ?? null,
    ...(extra ?? {}),
  });
}

export async function readListFilters(query: Record<string, unknown>): Promise<ListFilters> {
  const metric = query.metric_mode;
  if (metric !== undefined && (typeof metric !== 'string' || !validMetricModes.has(metric))) {
    throw new InputError('Invalid metric_mode');
  }
  const own = {
    limit: queryNumber(query.limit, 'limit', 1, MAX_LIST_LIMIT),
    offset: queryNumber(query.offset, 'offset', 0, 1_000_000_000) ?? 0,
    metricMode: (metric as MetricMode | undefined) ?? 'total_count',
    search: queryText(query.search, 'search', 300),
    individualThreshold: queryThreshold(query.individual_threshold, 'individual_threshold'),
    institutionalThreshold: queryThreshold(query.institutional_threshold, 'institutional_threshold'),
    averageThreshold: queryThreshold(query.average_threshold, 'average_threshold'),
  };
  return { ...(await readPaperFilters(query)), ...own };
}

/** Appends LIMIT/OFFSET for the filters' page (an offset alone works too) and pushes their values. */
export function addPaging(sql: string, params: unknown[], f: Pick<ListFilters, 'limit' | 'offset'>): string {
  if (f.limit !== undefined) {
    params.push(f.limit);
    if (f.offset > 0) { params.push(f.offset); return `${sql} LIMIT ? OFFSET ?`; }
    return `${sql} LIMIT ?`;
  }
  if (f.offset > 0) { params.push(f.offset); return `${sql} LIMIT -1 OFFSET ?`; }
  return sql;
}
