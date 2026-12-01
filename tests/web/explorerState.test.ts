import assert from 'node:assert/strict';
import test from 'node:test';
import {
  computeLocationCounts,
  entryId,
  entryName,
  entrySecondary,
  filterAndSortEntries,
  filterByLocations,
  filterThresholdedEntries,
  filterValues,
  matchesSearch,
  networkKStops,
  normalizePaperQuery,
  selectNetworkEntries,
  snapNetworkK,
  snapToStep,
  stepNetworkK,
  thresholdCaps,
  toggleTopicSelection,
} from '../../src/hooks/explorerFiltering';
import {
  BoundedCache,
  buildDetailUrl,
  detailCache,
  detailFilterSignature,
  fetchDetailWithStatus,
  formatMetricScore,
  getAuthorLink,
  getInstitutionLink,
  paperMetricScore,
  syncDetailCacheGeneration,
  type DetailFilterParams,
} from '../../src/components/Rows/utils';
import { formatSliderValue } from '../../src/components/Sidebar/RangeSlider';
import type { InstitutionEntry, ResearcherEntry, Taxonomy } from '../../src/types';

const inst = (overrides: Partial<InstitutionEntry> = {}): InstitutionEntry => ({
  institution_id: 'I1',
  institution_name: 'Alpha Institute',
  location_code: 'US',
  ror: null,
  openalex_id: 'I1',
  total_fractional_score: 10,
  core_faculty_count: 5,
  paper_count: 12,
  location: 'US',
  region: 'North America',
  ...overrides,
});

const res = (overrides: Partial<ResearcherEntry> = {}): ResearcherEntry => ({
  type: 'researcher',
  author_id: 'A1',
  author_name: 'Alice Smith',
  orcid: null,
  openalex_id: 'A1',
  total_fractional_score: 2.5,
  paper_count: 4,
  max_year: 2024,
  latest_affiliation: 'Alpha Institute',
  location_code: 'US',
  location: 'US',
  region: 'North America',
  ...overrides,
});

test('entry accessors, search matching, filterValues, and thresholdCaps handle institutions and researchers', () => {
  const i = inst({ institution_id: 'I42', institution_name: 'Beta Lab', location: 'Germany', region: 'Europe' });
  const r = res({ author_id: 'A99', author_name: 'Bob Jones', latest_affiliation: 'ETH Zurich', location: 'Switzerland', region: 'Europe' });

  assert.equal(entryId(i), 'I42');
  assert.equal(entryName(i), 'Beta Lab');
  assert.equal(entrySecondary(i), 'Germany');
  assert.equal(entryId(r), 'A99');
  assert.equal(entryName(r), 'Bob Jones');
  assert.equal(entrySecondary(r), 'ETH Zurich');

  assert.equal(matchesSearch(i, 'beta'), true);
  assert.equal(matchesSearch(i, 'germany'), true);
  assert.equal(matchesSearch(i, 'zurich'), false);
  assert.equal(matchesSearch(r, 'zurich'), true);
  assert.equal(matchesSearch(r, 'switz'), true);
  assert.equal(matchesSearch(r, ''), true);

  assert.deepEqual(filterValues(['b', 'a'], 'any'), ['a', 'b']);
  assert.deepEqual(filterValues(['b', 'a'], 'all'), ['a+b']);
  assert.deepEqual(filterValues(['a'], 'all'), ['a']);

  assert.deepEqual(thresholdCaps('institution', 'adj_frac_count'), {
    indvMax: 2.0, indvStep: 0.05, instMax: 30.0, instStep: 1.0, avgMax: 2.5, avgStep: 0.05,
  });
  assert.deepEqual(thresholdCaps('institution', 'frac_count'), {
    indvMax: 3.0, indvStep: 0.1, instMax: 45.0, instStep: 1.0, avgMax: 3.5, avgStep: 0.1,
  });
  assert.deepEqual(thresholdCaps('researcher', 'total_count'), {
    indvMax: 10.0, indvStep: 1.0, instMax: 30.0, instStep: 1.0, avgMax: 2.5, avgStep: 0.05,
  });
});

test('filterThresholdedEntries enforces thresholds including zero-faculty average guard and 9-decimal rounding', () => {
  const list = [
    inst({ institution_id: 'I1', institution_name: 'Pass All', total_fractional_score: 0.9999999999, core_faculty_count: 2 }),
    inst({ institution_id: 'I2', institution_name: 'No Named Faculty', total_fractional_score: 5, core_faculty_count: 0 }),
    inst({ institution_id: 'I3', institution_name: '   ', total_fractional_score: 20, core_faculty_count: 4 }),
    inst({ institution_id: 'I4', institution_name: 'Low Avg', total_fractional_score: 1, core_faculty_count: 10 }),
  ];

  const instOut = filterThresholdedEntries(list, {
    viewMode: 'institution',
    facultyMinContribution: 0,
    institutionMinContribution: 1,
    avgContributionMin: 0.5,
  });
  assert.deepEqual(instOut.map(entryId), ['I1']);

  // core_faculty_count === 0 is excluded whenever average threshold > 0
  const avgOnly = filterThresholdedEntries(list, {
    viewMode: 'institution',
    facultyMinContribution: 0,
    institutionMinContribution: 0,
    avgContributionMin: 0.1,
  });
  assert.deepEqual(avgOnly.map(entryId), ['I1', 'I4']);

  const rList = [
    res({ author_id: 'A1', total_fractional_score: 0.4999999999 }),
    res({ author_id: 'A2', total_fractional_score: 0.49 }),
  ];
  assert.deepEqual(
    filterThresholdedEntries(rList, {
      viewMode: 'researcher',
      facultyMinContribution: 0.5,
      institutionMinContribution: 0,
      avgContributionMin: 0,
    }).map(entryId),
    ['A1'],
  );
});

test('filterByLocations, computeLocationCounts, filterAndSortEntries, and selectNetworkEntries work deterministically', () => {
  const items = [
    inst({ institution_id: 'I1', institution_name: 'Zeta', total_fractional_score: 5, location: 'Germany', region: 'Europe' }),
    inst({ institution_id: 'I2', institution_name: 'Alpha', total_fractional_score: 5, location: 'US', region: 'North America' }),
    inst({ institution_id: 'I3', institution_name: 'Beta', total_fractional_score: 8, location: '', region: '' }),
  ];

  assert.deepEqual(computeLocationCounts(items), {
    locations: { Germany: 1, US: 1, Unknown: 1 },
    regions: { Europe: 1, 'North America': 1, Global: 1 },
  });
  assert.deepEqual(filterByLocations(items, ['Unknown']).map(entryId), ['I3']);
  assert.deepEqual(filterByLocations(items, []).length, 3);

  // Score ties break alphabetically ascending regardless of direction
  assert.deepEqual(filterAndSortEntries(items, '', { column: 'score', direction: 'desc' }).map(entryId), ['I3', 'I2', 'I1']);
  assert.deepEqual(filterAndSortEntries(items, '', { column: 'institution', direction: 'asc' }).map(entryId), ['I2', 'I3', 'I1']);
  assert.deepEqual(selectNetworkEntries(items, 2).map(entryId), ['I3', 'I1']);
});

test('BoundedCache evicts LRU entries and expires by TTL, and syncDetailCacheGeneration resets on new builds', () => {
  const cache = new BoundedCache<number>(2, 60_000);
  cache.set('a', 1);
  cache.set('b', 2);
  assert.equal(cache.get('a'), 1); // promotes 'a' so 'b' is least recently used
  cache.set('c', 3);
  assert.equal(cache.size, 2);
  assert.equal(cache.get('b'), undefined);
  assert.equal(cache.get('a'), 1);
  assert.equal(cache.get('c'), 3);

  // TTL expiry
  const shortCache = new BoundedCache<string>(4, 50);
  const originalNow = Date.now;
  let now = 10_000;
  Date.now = () => now;
  try {
    shortCache.set('k', 'v');
    assert.equal(shortCache.get('k'), 'v');
    now += 60;
    assert.equal(shortCache.get('k'), undefined);
    assert.equal(shortCache.size, 0);
  } finally {
    Date.now = originalNow;
  }

  detailCache.clear();
  syncDetailCacheGeneration('2026-01-01T00:00:00Z');
  detailCache.set('u1', { ok: true });
  syncDetailCacheGeneration('2026-01-01T00:00:00Z');
  assert.deepEqual(detailCache.get('u1'), { ok: true });
  syncDetailCacheGeneration(undefined);
  assert.deepEqual(detailCache.get('u1'), { ok: true });
  syncDetailCacheGeneration('2026-01-02T00:00:00Z');
  assert.equal(detailCache.size, 0);
});

test('Row helpers build canonical URLs, signatures, profile links, and paper scores', () => {
  const filters: DetailFilterParams = {
    metricMode: 'frac_count',
    startYear: 2020,
    endYear: 2024,
    facultyMinContribution: 0.5,
    topicFilter: ['t1'],
    platformFilter: ['p1'],
    selectedVenues: ['Venue B', 'Venue A'],
    selectedLocations: ['US', 'DE'],
    paperQuery: 'spin',
  };

  const withLoc = buildDetailUrl('/api/faculty', { inst_id: 'I1' }, filters, true, 'http://example.test');
  const withoutLoc = buildDetailUrl('/api/institutions', { author_id: 'A1' }, filters, false, 'http://example.test');

  assert.deepEqual(withLoc.searchParams.getAll('location'), ['DE', 'US']);
  assert.deepEqual(withLoc.searchParams.getAll('venue'), ['Venue A', 'Venue B']);
  assert.equal(withLoc.searchParams.get('inst_id'), 'I1');
  assert.deepEqual(withoutLoc.searchParams.getAll('location'), []);
  assert.equal(withoutLoc.searchParams.get('author_id'), 'A1');
  // Only the faculty route thresholds by contribution; the others ignore thresholds, so they are not sent.
  assert.equal(withLoc.searchParams.get('individual_threshold'), '0.5');
  assert.equal(withoutLoc.searchParams.has('individual_threshold'), false);
  assert.equal(withLoc.searchParams.has('institutional_threshold'), false);
  assert.equal(withLoc.searchParams.has('average_threshold'), false);

  const changedThreshold = { ...filters, facultyMinContribution: 0.9 };
  assert.notEqual(detailFilterSignature(filters, true), detailFilterSignature(changedThreshold, true));
  assert.equal(detailFilterSignature(filters, false), detailFilterSignature(changedThreshold, false));

  const changedLoc = { ...filters, selectedLocations: ['FR'] };
  assert.notEqual(detailFilterSignature(filters, true), detailFilterSignature(changedLoc, true));
  assert.equal(detailFilterSignature(filters, false), detailFilterSignature(changedLoc, false));

  assert.equal(getInstitutionLink({ ror: '0123', institution_id: 'I1' }), 'https://ror.org/0123');
  assert.equal(getInstitutionLink({ ror: null, openalex_id: null, institution_id: 'NO_INST_1' }), null);
  assert.equal(getInstitutionLink({ ror: null, openalex_id: null, institution_id: 'I42' }), 'https://openalex.org/I42');

  assert.equal(getAuthorLink({ orcid: '0000-0001', author_id: 'A1' }), 'https://orcid.org/0000-0001');
  assert.equal(getAuthorLink({ orcid: null, openalex_id: 'NO_ID_1', author_id: 'NO_ID_1' }), null);
  assert.equal(getAuthorLink({ orcid: null, openalex_id: null, author_id: 'A77' }), 'https://openalex.org/A77');

  const samplePaper = { paper_id: 'W1', title: 'T', year: 2024, venue_name: 'V', score_share: 0.25, canonical_author_count: 2 };
  assert.equal(paperMetricScore(samplePaper, 'adj_frac_count'), 0.25);
  assert.equal(paperMetricScore(samplePaper, 'frac_count'), 0.5);
  assert.equal(paperMetricScore(samplePaper, 'total_count'), 1);
});

test('filterAndSortEntries and selectNetworkEntries round scores to 9 decimals before ordering', () => {
  const alpha = inst({ institution_id: 'I1', institution_name: 'Alpha Institute', total_fractional_score: 10 });
  const zetaNoise = inst({ institution_id: 'I2', institution_name: 'Zeta Institute', total_fractional_score: 10 + 1e-11 });
  const zetaSig = inst({ institution_id: 'I3', institution_name: 'Zeta Institute', total_fractional_score: 10 + 1e-8 });

  // Sub-1e-9 float noise ties and falls back to alphabetical name order rather than flipping rank.
  assert.deepEqual(
    filterAndSortEntries([zetaNoise, alpha], '', { column: 'score', direction: 'desc' }).map(entryId),
    ['I1', 'I2'],
  );
  assert.deepEqual(
    filterAndSortEntries([alpha, zetaSig], '', { column: 'score', direction: 'desc' }).map(entryId),
    ['I3', 'I1'],
  );

  // Top-k selection keeps server tie order when difference is below 1e-9, and promotes >= 1e-8 deltas.
  assert.deepEqual(selectNetworkEntries([alpha, zetaNoise], 1).map(entryId), ['I1']);
  assert.deepEqual(selectNetworkEntries([alpha, zetaSig], 1).map(entryId), ['I3']);
});

test('formatMetricScore and formatSliderValue format integer and decimal metrics cleanly', () => {
  assert.equal(formatMetricScore(0, 'total_count'), '0');
  assert.equal(formatMetricScore(-0, 'total_count'), '0');
  assert.equal(formatMetricScore(1, 'total_count'), '1');
  assert.equal(formatMetricScore(1423, 'total_count'), (1423).toLocaleString());
  assert.equal(formatMetricScore(42.2, 'total_count'), '42');
  assert.equal(formatMetricScore(Number.NaN, 'total_count'), '0');

  assert.equal(formatMetricScore(12.345, 'adj_frac_count'), '12.35');
  assert.equal(formatMetricScore(0, 'frac_count'), '0.00');
  assert.equal(formatMetricScore(Number.NaN, 'none'), '0.00');

  assert.equal(formatSliderValue(0, 1), '0');
  assert.equal(formatSliderValue(-0, 1), '0');
  assert.equal(formatSliderValue(85, 1), '85');
  assert.equal(formatSliderValue(0.5, 0.5), '0.5');
  assert.equal(formatSliderValue(6, 0.5), '6.0');
  assert.equal(formatSliderValue(3, 0.1), '3.0');
  assert.equal(formatSliderValue(0.05, 0.05), '0.05');
  assert.equal(formatSliderValue(2.5, 0.05), '2.50');
});

test('snapToStep, metricMode=none threshold gating, and detail URL gating keep hidden thresholds inactive', () => {
  assert.equal(snapToStep(1.5, 10, 1), 2);
  assert.equal(snapToStep(1.53, 3.0, 0.1), 1.5);
  assert.equal(snapToStep(0.07, 2.0, 0.05), 0.05);
  assert.equal(snapToStep(12, 10, 1), 10);
  assert.equal(snapToStep(-2, 10, 1), 0);
  assert.equal(snapToStep(Number.NaN, 10, 1), 0);

  const items = [
    inst({ institution_id: 'I1', institution_name: 'Small Inst', total_fractional_score: 1, core_faculty_count: 4 }),
    inst({ institution_id: 'I_BLANK', institution_name: '   ', total_fractional_score: 20, core_faculty_count: 1 }),
  ];
  assert.deepEqual(
    filterThresholdedEntries(items, {
      viewMode: 'institution',
      metricMode: 'none',
      facultyMinContribution: 5,
      institutionMinContribution: 20,
      avgContributionMin: 5,
    }).map(entryId),
    ['I1'],
  );
  assert.deepEqual(
    filterThresholdedEntries([res({ author_id: 'A1', total_fractional_score: 1 })], {
      viewMode: 'researcher',
      metricMode: 'none',
      facultyMinContribution: 5,
      institutionMinContribution: 0,
      avgContributionMin: 0,
    }).map(entryId),
    ['A1'],
  );

  const noneFilters: DetailFilterParams = {
    metricMode: 'none',
    startYear: 2020,
    endYear: 2024,
    facultyMinContribution: 4,
    topicFilter: [],
    platformFilter: [],
    selectedVenues: [],
    selectedLocations: ['DE'],
    paperQuery: '',
  };
  const facultyNone = buildDetailUrl('/api/faculty', { inst_id: 'I1' }, noneFilters, true, 'http://example.test');
  assert.equal(facultyNone.searchParams.has('individual_threshold'), false);
  assert.equal(
    detailFilterSignature(noneFilters, true),
    detailFilterSignature({ ...noneFilters, facultyMinContribution: 9 }, true),
  );
});

test('networkKStops, snapNetworkK, and stepNetworkK support pointer snapping and keyboard arrows across edge bounds', () => {
  const fullStops = networkKStops(50, 500, 25);
  assert.equal(fullStops[0], 50);
  assert.equal(fullStops[fullStops.length - 1], 500);
  assert.equal(fullStops.length, 19);

  // Small 51..62 range: minimum 50 remains reachable instead of snapping straight to max.
  assert.deepEqual(networkKStops(50, 55, 25), [50, 55]);
  assert.equal(snapNetworkK(51, 50, 55, 25), 50);
  assert.equal(snapNetworkK(54, 50, 55, 25), 55);
  assert.equal(stepNetworkK(50, 1, 50, 55, 25), 55);
  assert.equal(stepNetworkK(55, -1, 50, 55, 25), 50);

  // Non-multiple max above a 25-step stop keeps max as the final stop.
  const oddStops = networkKStops(50, 260, 25);
  assert.deepEqual(oddStops.slice(-2), [250, 260]);
  assert.equal(snapNetworkK(254, 50, 260, 25), 250);
  assert.equal(snapNetworkK(256, 50, 260, 25), 260);
  assert.equal(stepNetworkK(250, 1, 50, 260, 25), 260);
  assert.equal(stepNetworkK(260, -1, 50, 260, 25), 250);
  assert.equal(stepNetworkK(50, -1, 50, 500, 25), 50);
  assert.equal(stepNetworkK(500, 1, 50, 500, 25), 500);
});

test('toggleTopicSelection expands/collapses subtopics under Any and narrows safely under All', () => {
  const taxonomy: Taxonomy = {
    topics: [
      {
        id: 't1', name: 'T1', definition: '',
        subtopics: [
          { id: 't1/s1', name: 'S1', definition: '' },
          { id: 't1/s2', name: 'S2', definition: '' },
          { id: 't1/s3', name: 'S3', definition: '' },
        ],
      },
      {
        id: 't2', name: 'T2', definition: '',
        subtopics: [{ id: 't2/only', name: 'Only', definition: '' }],
      },
      {
        id: 't3', name: 'T3', definition: '',
        subtopics: [
          { id: 't3/a', name: 'A', definition: '' },
          { id: 't3/b', name: 'B', definition: '' },
        ],
      },
    ],
    platforms: [],
  };

  // Unchecking one subtopic under a checked parent leaves the remaining siblings selected.
  const withoutS2 = toggleTopicSelection(['t1'], 't1/s2', taxonomy, 'any', 16);
  assert.deepEqual(withoutS2, ['t1/s1', 't1/s3']);
  // Re-checking the last missing sibling collapses back to the parent topic.
  assert.deepEqual(toggleTopicSelection(withoutS2, 't1/s2', taxonomy, 'any', 16), ['t1']);
  // Single-subtopic parent unchecks cleanly to empty.
  assert.deepEqual(toggleTopicSelection(['t2'], 't2/only', taxonomy, 'any', 16), []);

  // Under All of these, clicking a subtopic narrows the parent to that subtopic and enforces maxAll.
  assert.deepEqual(toggleTopicSelection(['t1'], 't1/s2', taxonomy, 'all', 16), ['t1/s2']);
  assert.deepEqual(toggleTopicSelection(['t1/s1', 't3/a'], 't2/only', taxonomy, 'all', 2), ['t1/s1', 't3/a']);
  assert.deepEqual(toggleTopicSelection(['t1', 't3'], 't1/s1', taxonomy, 'all', 2), ['t3', 't1/s1']);
  assert.deepEqual(toggleTopicSelection(['t1/s1', 't1/s2'], 't1', taxonomy, 'all', 2), ['t1']);
  assert.deepEqual(toggleTopicSelection(['t1/s1', 't3/a'], 't1/s1', taxonomy, 'all', 2), ['t3/a']);
});

test('filterAndSortEntries keeps blank affiliations last and fetchDetailWithStatus reports cache hits', async () => {
  const researchers = [
    res({ author_id: 'A1', author_name: 'Zed', latest_affiliation: '' }),
    res({ author_id: 'A2', author_name: 'Beth', latest_affiliation: 'Alpha Univ' }),
    res({ author_id: 'A3', author_name: 'Amy', latest_affiliation: '   ' }),
    res({ author_id: 'A4', author_name: 'Carl', latest_affiliation: 'Zeta Lab' }),
  ];

  assert.deepEqual(
    filterAndSortEntries(researchers, '', { column: 'secondary', direction: 'asc' }).map(entryId),
    ['A2', 'A4', 'A3', 'A1'],
  );
  assert.deepEqual(
    filterAndSortEntries(researchers, '', { column: 'secondary', direction: 'desc' }).map(entryId),
    ['A4', 'A2', 'A3', 'A1'],
  );

  detailCache.clear();
  const originalFetch = globalThis.fetch;
  let calls = 0;
  globalThis.fetch = (async () => {
    calls += 1;
    return new Response(JSON.stringify({ ok: true }), {
      status: 200,
      headers: { 'Content-Type': 'application/json' },
    });
  }) as typeof fetch;

  try {
    const url = new URL('http://example.test/api/faculty?inst_id=I1');
    const first = await fetchDetailWithStatus<{ ok: boolean }>(url, new AbortController().signal);
    assert.deepEqual(first, { data: { ok: true }, cached: false });
    assert.equal(calls, 1);

    const second = await fetchDetailWithStatus<{ ok: boolean }>(url, new AbortController().signal);
    assert.deepEqual(second, { data: { ok: true }, cached: true });
    assert.equal(calls, 1);
  } finally {
    globalThis.fetch = originalFetch;
    detailCache.clear();
  }

  assert.equal(normalizePaperQuery('  surface   code  '), 'surface   code');
  assert.equal(normalizePaperQuery(`${'x'.repeat(299)} abc`), 'x'.repeat(299));
});
