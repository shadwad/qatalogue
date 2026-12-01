/**
 * In-memory Uint32Array bitset facet & filter engine (~1.15 MB RAM for ~42k papers across ~220 facets).
 *
 * Rebuilt lazily once per serve.db generation (cleared via onDatabaseChange). Powers:
 *   - GET /api/topics/counts   (all ~220 leave-one-out facet counts in <1 ms via fused SWAR popcountAnd)
 *   - GET /api/stats/chart     (exact paper ID extraction + reference baseline year counts in microseconds)
 *   - GET /api/stats/evidence  (instant filtered candidate extraction)
 */
import { getDb, onDatabaseChange } from './db';
import type { PaperFilters } from './paperFilters';
import { isCompoundFilter, locationDetails } from './utils';

const db = getDb();

export interface BitsetIndex {
  n: number;
  words: number;
  paperIds: string[];
  paperIndex: Map<string, number>;
  allBits: Uint32Array;
  byTopic: Map<string, Uint32Array>;
  byPlatform: Map<string, Uint32Array>;
  byVenueId: Map<string, Uint32Array>;
  byVenueName: Map<string, Uint32Array>;
  byYear: Map<number, Uint32Array>;
  byLocationCode: Map<string, Uint32Array>;
  byLocationName: Map<string, Uint32Array>;
  byRegion: Map<string, Uint32Array>;
}

let cachedIndex: BitsetIndex | null = null;
onDatabaseChange(() => { cachedIndex = null; });

/** 32-bit SWAR Hamming weight (branchless, exact on unsigned 32-bit integers). */
export function popcount32(x: number): number {
  let v = x - ((x >>> 1) & 0x55555555);
  v = (v & 0x33333333) + ((v >>> 2) & 0x33333333);
  return (Math.imul((v + (v >>> 4)) & 0x0f0f0f0f, 0x01010101) >>> 24);
}

export function popcount(bits: Uint32Array): number {
  let total = 0;
  for (let i = 0; i < bits.length; i++) {
    const w = bits[i];
    if (w !== 0) total += popcount32(w);
  }
  return total;
}

/** Zero-allocation fused bitwise AND + SWAR popcount. */
export function popcountAnd(a: Uint32Array, b: Uint32Array): number {
  let total = 0;
  const len = a.length;
  for (let i = 0; i < len; i++) {
    const w = a[i] & b[i];
    if (w !== 0) total += popcount32(w);
  }
  return total;
}

function setBit(bits: Uint32Array, idx: number): void {
  bits[idx >>> 5] |= 1 << (idx & 31);
}

function getOrCreateBitset<K>(map: Map<K, Uint32Array>, key: K, words: number): Uint32Array {
  let bits = map.get(key);
  if (!bits) {
    bits = new Uint32Array(words);
    map.set(key, bits);
  }
  return bits;
}

function andInto(dst: Uint32Array, src: Uint32Array): void {
  for (let i = 0; i < dst.length; i++) dst[i] &= src[i];
}

function orInto(dst: Uint32Array, src: Uint32Array): void {
  for (let i = 0; i < dst.length; i++) dst[i] |= src[i];
}

export function getBitsetIndex(): BitsetIndex {
  if (cachedIndex) return cachedIndex;

  const paperRows = db.prepare(
    'SELECT paper_id, year, venue_id, venue_name FROM paper_facts ORDER BY paper_id',
  ).all() as Array<{ paper_id: string; year: number | null; venue_id: string | null; venue_name: string | null }>;

  const n = paperRows.length;
  const words = (n + 31) >>> 5;
  const paperIds = new Array<string>(n);
  const paperIndex = new Map<string, number>();
  const allBits = new Uint32Array(words);
  const byTopic = new Map<string, Uint32Array>();
  const byPlatform = new Map<string, Uint32Array>();
  const byVenueId = new Map<string, Uint32Array>();
  const byVenueName = new Map<string, Uint32Array>();
  const byYear = new Map<number, Uint32Array>();
  const byLocationCode = new Map<string, Uint32Array>();
  const byLocationName = new Map<string, Uint32Array>();
  const byRegion = new Map<string, Uint32Array>();

  for (let i = 0; i < n; i++) {
    const r = paperRows[i];
    paperIds[i] = r.paper_id;
    paperIndex.set(r.paper_id, i);
    setBit(allBits, i);
    if (r.year !== null) setBit(getOrCreateBitset(byYear, r.year, words), i);
    if (r.venue_id) setBit(getOrCreateBitset(byVenueId, r.venue_id, words), i);
    if (r.venue_name && r.venue_name !== '') setBit(getOrCreateBitset(byVenueName, r.venue_name, words), i);
  }

  const topicRows = db.prepare('SELECT paper_id, topic_id FROM paper_topics').all() as Array<{ paper_id: string; topic_id: string }>;
  for (const r of topicRows) {
    const idx = paperIndex.get(r.paper_id);
    if (idx !== undefined) setBit(getOrCreateBitset(byTopic, r.topic_id, words), idx);
  }

  const platformRows = db.prepare('SELECT DISTINCT paper_id, platform_id FROM paper_platforms').all() as Array<{ paper_id: string; platform_id: string }>;
  for (const r of platformRows) {
    const idx = paperIndex.get(r.paper_id);
    if (idx !== undefined) setBit(getOrCreateBitset(byPlatform, r.platform_id, words), idx);
  }

  const papersWithLoc = new Uint32Array(words);
  const locRows = db.prepare('SELECT DISTINCT paper_id, location_code AS code FROM author_institution_paper_facts')
    .all() as Array<{ paper_id: string; code: string | null }>;
  for (const r of locRows) {
    const idx = paperIndex.get(r.paper_id);
    if (idx === undefined) continue;
    setBit(papersWithLoc, idx);
    const code = String(r.code ?? '').trim().toUpperCase();
    setBit(getOrCreateBitset(byLocationCode, code, words), idx);
    const { location, region } = locationDetails(r.code);
    setBit(getOrCreateBitset(byLocationName, location, words), idx);
    setBit(getOrCreateBitset(byRegion, region || 'Global', words), idx);
  }
  // Unaffiliated papers have no author_institution_paper_facts rows and map to Global -> Unknown.
  for (let i = 0; i < n; i++) {
    if ((papersWithLoc[i >>> 5] & (1 << (i & 31))) !== 0) continue;
    setBit(getOrCreateBitset(byLocationCode, '', words), i);
    setBit(getOrCreateBitset(byLocationName, 'Unknown', words), i);
    setBit(getOrCreateBitset(byRegion, 'Global', words), i);
  }

  cachedIndex = {
    n, words, paperIds, paperIndex, allBits,
    byTopic, byPlatform, byVenueId, byVenueName, byYear, byLocationCode, byLocationName, byRegion,
  };
  return cachedIndex;
}

/** Evaluate plain (OR) and compound "a+b" (AND) filter values over a facet map, intersecting into `mask`. */
function applyAnyOrAllFilter(mask: Uint32Array, values: readonly string[], map: Map<string, Uint32Array>, words: number): void {
  if (!values.length) return;
  const combined = new Uint32Array(words);
  for (const raw of values) {
    if (!isCompoundFilter(raw)) {
      const bits = map.get(raw);
      if (bits) orInto(combined, bits);
      continue;
    }
    const members = raw.split('+').map(m => m.trim()).filter(Boolean);
    if (!members.length) continue; // degenerate "+" contributes 0 matches
    const first = map.get(members[0]);
    if (!first) continue;
    const part = new Uint32Array(first);
    let empty = false;
    for (let k = 1; k < members.length; k++) {
      const next = map.get(members[k]);
      if (!next) { empty = true; break; }
      andInto(part, next);
    }
    if (!empty) orInto(combined, part);
  }
  andInto(mask, combined);
}

/** Build the exact matching-paper bitset for `filters` (optionally omitting one facet for leave-one-out counts). */
export function buildFilterBitset(
  idx: BitsetIndex,
  filters: PaperFilters,
  skip: 'topics' | 'platforms' | 'venues' | 'locations' | null = null,
): Uint32Array {
  const { words } = idx;
  const mask = new Uint32Array(idx.allBits);

  if (filters.startYear !== undefined || filters.endYear !== undefined) {
    const lo = filters.startYear ?? -Infinity;
    const hi = filters.endYear ?? Infinity;
    const yearMask = new Uint32Array(words);
    for (const [year, bits] of idx.byYear) {
      if (year >= lo && year <= hi) orInto(yearMask, bits);
    }
    andInto(mask, yearMask);
  }

  if (filters.paperSet !== null) {
    const setMask = new Uint32Array(words);
    const ids = JSON.parse(filters.paperSet) as string[];
    for (const pid of ids) {
      const pIdx = idx.paperIndex.get(pid);
      if (pIdx !== undefined) setBit(setMask, pIdx);
    }
    andInto(mask, setMask);
  }

  if (skip !== 'platforms' && filters.platforms.length) {
    applyAnyOrAllFilter(mask, filters.platforms, idx.byPlatform, words);
  }

  if (skip !== 'topics' && filters.topics.length) {
    applyAnyOrAllFilter(mask, filters.topics, idx.byTopic, words);
  }

  if (skip !== 'venues' && filters.venues.length) {
    const venueMask = new Uint32Array(words);
    for (const vid of filters.venues) {
      const bits = idx.byVenueId.get(vid);
      if (bits) orInto(venueMask, bits);
    }
    andInto(mask, venueMask);
  }

  if (skip !== 'locations' && filters.locations.length) {
    const locMask = new Uint32Array(words);
    for (const loc of filters.locations) {
      const bits = idx.byLocationCode.get(loc);
      if (bits) orInto(locMask, bits);
    }
    andInto(mask, locMask);
  }

  return mask;
}

/** Paper-index bitmask matching any of `locations` (normalized codes, including '' for Unknown/unaffiliated). */
export function locationPaperMask(locations: readonly string[]): { idx: BitsetIndex; mask: Uint32Array } {
  const idx = getBitsetIndex();
  const mask = new Uint32Array(idx.words);
  for (const loc of locations) {
    const bits = idx.byLocationCode.get(loc);
    if (bits) orInto(mask, bits);
  }
  return { idx, mask };
}

/** Extract all matching `paper_id`s from a bitset via fast lowest-set-bit scanning. */
export function extractMatchingIds(bits: Uint32Array, paperIds: readonly string[]): string[] {
  const out: string[] = [];
  for (let w = 0; w < bits.length; w++) {
    let word = bits[w];
    const base = w << 5;
    while (word !== 0) {
      const lsb = word & -word;
      const bit = 31 - Math.clz32(lsb);
      out.push(paperIds[base + bit]);
      word ^= lsb;
    }
  }
  return out;
}

export function matchingPaperIds(
  filters: PaperFilters,
  skip: 'topics' | 'platforms' | 'venues' | 'locations' | null = null,
): string[] {
  const idx = getBitsetIndex();
  return extractMatchingIds(buildFilterBitset(idx, filters, skip), idx.paperIds);
}

export function yearCountsForFilter(
  filters: PaperFilters,
  skip: 'topics' | 'platforms' | 'venues' | 'locations' | null = null,
): Record<string, number> {
  const idx = getBitsetIndex();
  const mask = buildFilterBitset(idx, filters, skip);
  const out: Record<string, number> = {};
  for (const [year, bits] of idx.byYear) {
    const n = popcountAnd(mask, bits);
    if (n > 0) out[String(year)] = n;
  }
  return out;
}

export interface FacetCountsResponse {
  topics: Record<string, number>;
  platforms: Record<string, number>;
  venues: Record<string, number>;
  locations?: Record<string, number>;
  regions?: Record<string, number>;
  total: number;
}

function countMap(mask: Uint32Array, facets: Map<string, Uint32Array>): Record<string, number> {
  const out: Record<string, number> = {};
  for (const [key, bits] of facets) {
    const n = popcountAnd(mask, bits);
    if (n > 0) out[key] = n;
  }
  return out;
}

/** All leave-one-out facet counts for GET /api/topics/counts in a single sub-millisecond in-memory pass. */
export function computeFacetCounts(filters: PaperFilters, includeLocations: boolean): FacetCountsResponse {
  const idx = getBitsetIndex();
  const allMask = buildFilterBitset(idx, filters, null);
  const topicMask = filters.topics.length ? buildFilterBitset(idx, filters, 'topics') : allMask;
  const platformMask = filters.platforms.length ? buildFilterBitset(idx, filters, 'platforms') : allMask;
  const venueMask = filters.venues.length ? buildFilterBitset(idx, filters, 'venues') : allMask;

  const result: FacetCountsResponse = {
    topics: countMap(topicMask, idx.byTopic),
    platforms: countMap(platformMask, idx.byPlatform),
    venues: countMap(venueMask, idx.byVenueName),
    total: popcount(allMask),
  };

  if (includeLocations) {
    const locMask = filters.locations.length ? buildFilterBitset(idx, filters, 'locations') : allMask;
    result.locations = countMap(locMask, idx.byLocationName);
    result.regions = countMap(locMask, idx.byRegion);
  }

  return result;
}
