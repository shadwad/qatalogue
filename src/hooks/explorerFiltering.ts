import {
  isResearcherEntry,
  type ExplorerEntry,
  type FilterMatch,
  type LocationCounts,
  type MetricMode,
  type SortColumn,
  type SortDirection,
  type Taxonomy,
  type ViewMode,
} from '../types';

const alphabetical = new Intl.Collator(undefined, { sensitivity: 'base' });
const round9 = (value: number) => Math.round(value * 1e9) / 1e9;

/** Canonicalizes a topic search string consistently across UI state and the 300-char API limit. */
export const normalizePaperQuery = (raw: string): string => raw.trim().slice(0, 300).trim();

export const entryId = (entry: ExplorerEntry): string =>
  isResearcherEntry(entry) ? entry.author_id : (entry.institution_id || entry.institution_name);

export const entryName = (entry: ExplorerEntry): string =>
  isResearcherEntry(entry) ? entry.author_name : entry.institution_name;

export const entrySecondary = (entry: ExplorerEntry): string =>
  (isResearcherEntry(entry) ? entry.latest_affiliation : entry.location) ?? '';

export function matchesSearch(entry: ExplorerEntry, query: string): boolean {
  const q = query.trim().toLowerCase();
  if (!q) return true;
  const fields = isResearcherEntry(entry)
    ? [entry.author_name, entry.location, entry.latest_affiliation]
    : [entry.institution_name, entry.location];
  return fields.some(s => typeof s === 'string' && s.toLowerCase().includes(q));
}

export function filterValues(selected: readonly string[], match: FilterMatch): string[] {
  const sorted = [...selected].sort();
  return match === 'all' && sorted.length >= 2 ? [sorted.join('+')] : sorted;
}

export function thresholdCaps(
  viewMode: ViewMode,
  metricMode: MetricMode,
): { indvMax: number; indvStep: number; instMax: number; instStep: number; avgMax: number; avgStep: number } {
  let indvMax = 2.0, indvStep = 0.05;
  let instMax = 30.0, instStep = 1.0;
  let avgMax = 2.5, avgStep = 0.05;

  if (viewMode === 'researcher') {
    if (metricMode === 'frac_count' || metricMode === 'adj_frac_count') {
      indvMax = 3.0;
      indvStep = 0.1;
    } else {
      indvMax = 10.0;
      indvStep = 1.0;
    }
  } else if (metricMode === 'frac_count') {
    indvMax = 3.0;
    indvStep = 0.1;
    instMax = 45.0;
    instStep = 1.0;
    avgMax = 3.5;
    avgStep = 0.1;
  } else if (metricMode === 'total_count' || metricMode === 'none') {
    indvMax = 10.0;
    indvStep = 1.0;
    instMax = 85.0;
    instStep = 1.0;
    avgMax = 6.0;
    avgStep = 0.5;
  }

  return { indvMax, indvStep, instMax, instStep, avgMax, avgStep };
}

export function snapToStep(value: number, max: number, step: number): number {
  if (!Number.isFinite(value) || value <= 0) return 0;
  const clamped = Math.min(value, max);
  if (!Number.isFinite(step) || step <= 0) return clamped;
  return Math.min(max, Math.max(0, round9(Math.round(clamped / step) * step)));
}

export function filterThresholdedEntries(
  entries: readonly ExplorerEntry[],
  opts: {
    viewMode: ViewMode;
    metricMode?: MetricMode;
    facultyMinContribution: number;
    institutionMinContribution: number;
    avgContributionMin: number;
  },
): ExplorerEntry[] {
  return entries.filter(entry => {
    if (!entryName(entry).trim()) return false;
    if (opts.metricMode === 'none') return true;
    const score = Number(entry.total_fractional_score ?? 0);
    const scoreR9 = round9(score);

    if (opts.viewMode === 'institution') {
      if (opts.institutionMinContribution > 0 && scoreR9 < opts.institutionMinContribution) {
        return false;
      }
      if (opts.avgContributionMin > 0) {
        const coreFaculty = isResearcherEntry(entry) ? 1 : Number(entry.core_faculty_count ?? 0);
        if (coreFaculty <= 0) return false;
        const avgScore = !isResearcherEntry(entry) && typeof entry.average_score === 'number'
          ? entry.average_score
          : !isResearcherEntry(entry) && typeof entry.named_total_fractional_score === 'number'
            ? entry.named_total_fractional_score / coreFaculty
            : score / coreFaculty;
        if (round9(avgScore) < opts.avgContributionMin) {
          return false;
        }
      }
    } else if (opts.facultyMinContribution > 0 && scoreR9 < opts.facultyMinContribution) {
      return false;
    }

    return true;
  });
}

export function filterByLocations(entries: readonly ExplorerEntry[], selectedLocations: readonly string[]): ExplorerEntry[] {
  if (selectedLocations.length === 0) return [...entries];
  const selected = new Set(selectedLocations);
  return entries.filter(entry => selected.has(entry.location || 'Unknown'));
}

export function computeLocationCounts(entries: readonly ExplorerEntry[]): LocationCounts {
  const locations: Record<string, number> = {};
  const regions: Record<string, number> = {};
  for (const entry of entries) {
    const location = entry.location || 'Unknown';
    const region = entry.region || 'Global';
    locations[location] = (locations[location] ?? 0) + 1;
    regions[region] = (regions[region] ?? 0) + 1;
  }
  return { locations, regions };
}

export function filterAndSortEntries(
  entries: readonly ExplorerEntry[],
  nameQuery: string,
  sortConfig: { column: SortColumn; direction: SortDirection },
): ExplorerEntry[] {
  const filtered = nameQuery.trim()
    ? entries.filter(entry => matchesSearch(entry, nameQuery))
    : [...entries];

  const compareByName = (a: ExplorerEntry, b: ExplorerEntry) => alphabetical.compare(entryName(a), entryName(b));
  filtered.sort((a, b) => {
    if (sortConfig.column === 'secondary') {
      const secA = entrySecondary(a).trim();
      const secB = entrySecondary(b).trim();
      if (!secA && !secB) return compareByName(a, b);
      if (!secA) return 1;
      if (!secB) return -1;
      const order = alphabetical.compare(secA, secB);
      return order ? (sortConfig.direction === 'asc' ? order : -order) : compareByName(a, b);
    }
    const order = sortConfig.column === 'score'
      ? round9(Number(a.total_fractional_score ?? 0)) - round9(Number(b.total_fractional_score ?? 0))
      : compareByName(a, b);
    return order ? (sortConfig.direction === 'asc' ? order : -order) : compareByName(a, b);
  });

  return filtered;
}

export function selectNetworkEntries(entries: readonly ExplorerEntry[], k: number): ExplorerEntry[] {
  return [...entries]
    .sort((a, b) => round9(Number(b.total_fractional_score ?? 0)) - round9(Number(a.total_fractional_score ?? 0)))
    .slice(0, k);
}

/** Ordered discrete stops for the Network Size slider: `{min, min+step, ..., <= max} U {max}`. */
export function networkKStops(min: number, max: number, step: number): number[] {
  if (max <= min) return [max];
  const stops: number[] = [];
  for (let v = min; v <= max; v += step) stops.push(v);
  if (stops[stops.length - 1] !== max) stops.push(max);
  return stops;
}

/** Snaps a raw pointer value to the nearest valid Network Size stop. */
export function snapNetworkK(raw: number, min: number, max: number, step: number): number {
  const stops = networkKStops(min, max, step);
  let best = stops[0];
  let bestDist = Math.abs(raw - best);
  for (let i = 1; i < stops.length; i++) {
    const d = Math.abs(raw - stops[i]);
    if (d < bestDist || (d === bestDist && raw > best)) {
      best = stops[i];
      bestDist = d;
    }
  }
  return best;
}

/** Steps one discrete stop up (+1) or down (-1) along the Network Size slider. */
export function stepNetworkK(current: number, delta: -1 | 1, min: number, max: number, step: number): number {
  const stops = networkKStops(min, max, step);
  let nearestIdx = 0;
  for (let i = 1; i < stops.length; i++) {
    if (Math.abs(stops[i] - current) < Math.abs(stops[nearestIdx] - current)) nearestIdx = i;
  }
  const nextIdx = Math.min(stops.length - 1, Math.max(0, nearestIdx + delta));
  return stops[nextIdx];
}

/** Toggles a topic or subtopic selection, expanding/collapsing siblings cleanly under "Any of these". */
export function toggleTopicSelection(
  prev: readonly string[],
  id: string,
  taxonomy: Taxonomy | null,
  match: FilterMatch,
  maxAll?: number,
): string[] {
  if (prev.includes(id)) return prev.filter(t => t !== id);
  const capBlocked = (nextLen: number) => match === 'all' && maxAll !== undefined && nextLen > maxAll;

  if (!id.includes('/')) {
    const next = [...prev.filter(t => !t.startsWith(`${id}/`)), id];
    return capBlocked(next.length) ? [...prev] : next;
  }

  const parentId = id.split('/')[0];
  const siblingIds = taxonomy?.topics.find(t => t.id === parentId)?.subtopics.map(s => s.id) ?? [];

  if (prev.includes(parentId)) {
    if (match === 'any' && siblingIds.length > 0) {
      return [...prev.filter(t => t !== parentId), ...siblingIds.filter(s => s !== id)];
    }
    return [...prev.filter(t => t !== parentId), id];
  }

  const next = [...prev, id];
  if (match === 'any' && siblingIds.length > 0 && siblingIds.every(s => next.includes(s))) {
    return [...next.filter(t => !t.startsWith(`${parentId}/`)), parentId];
  }
  return capBlocked(next.length) ? [...prev] : next;
}
