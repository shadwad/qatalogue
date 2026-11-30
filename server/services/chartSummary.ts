import { CHART_FIELDS, type ChartData, type Field, type NumericField, type NumericSummary } from '../../shared/chart';

export interface PaperCounts {
  authors: number | null;
  institutions: number | null;
  locations: number | null;
}
interface ChartInputs {
  ids: string[];
  row: Field;
  split: Field | '';
  bin: number;
  counts: (id: string) => PaperCounts;
  categories: (field: Field, id: string) => readonly string[];
}

interface WelfordAcc {
  n: number;
  mean: number;
  m2: number;
  values: number[];
}

interface Bucket {
  row: string; col: string; papers: number;
  acc: Record<NumericField, WelfordAcc>;
}

const numericFields: NumericField[] = ['authors', 'institutions', 'locations'];
const makeAcc = (): WelfordAcc => ({ n: 0, mean: 0, m2: 0, values: [] });
const makeBucketAcc = (): Record<NumericField, WelfordAcc> => ({
  authors: makeAcc(),
  institutions: makeAcc(),
  locations: makeAcc(),
});

function updateWelford(acc: WelfordAcc, value: number): void {
  acc.n += 1;
  const delta = value - acc.mean;
  acc.mean += delta / acc.n;
  const delta2 = value - acc.mean;
  acc.m2 += delta * delta2;
  acc.values.push(value);
}

/** Type-7 linear-interpolated quantile over a sorted non-empty numeric array. */
function quantile(sorted: readonly number[], p: number): number {
  const n = sorted.length;
  if (n === 1) return sorted[0];
  const idx = (n - 1) * p;
  const lo = Math.floor(idx);
  const hi = Math.ceil(idx);
  if (lo === hi) return sorted[lo];
  return sorted[lo] + (sorted[hi] - sorted[lo]) * (idx - lo);
}

function finalizeAcc(acc: WelfordAcc): NumericSummary | null {
  if (acc.n === 0) return null;
  const variance = acc.n > 1 ? acc.m2 / (acc.n - 1) : 0;
  const sd = Math.sqrt(Math.max(0, variance));
  const se = acc.n > 1 ? sd / Math.sqrt(acc.n) : 0;
  const sorted = acc.values.sort((a, b) => a - b);
  const q1 = quantile(sorted, 0.25);
  const median = quantile(sorted, 0.5);
  const q3 = quantile(sorted, 0.75);
  return { mean: acc.mean, se, sd, median, q1, q3, iqr: q3 - q1, n: acc.n };
}

// Visit each matching paper once. Row and column totals count distinct papers even
// when a paper contributes to several cells. Missing or invalid (< 1) measurements never enter a mean.
export function summarizeChart({ ids, row, split, bin, counts, categories }: ChartInputs): ChartData {
  const buckets = new Map<string, Map<string, Bucket>>();
  const rowTotals: Record<string, number> = Object.create(null);
  const colTotals: Record<string, number> = Object.create(null);
  const usesPlatform = row === 'platform' || split === 'platform';
  const taggedByRow: Record<string, number> | undefined = split === 'platform' ? Object.create(null) : undefined;
  let shown = 0;
  let tagged = 0;
  for (const id of ids) {
    const measurements = counts(id);
    let rows: readonly string[];
    if (CHART_FIELDS[row].kind === 'number') {
      const n = measurements[row as NumericField];
      rows = n === null || !Number.isFinite(n) || n < 1 ? [] : [String(1 + Math.floor((n - 1) / bin) * bin)];
    } else {
      rows = categories(row, id);
    }
    const cols = split ? categories(split, id) : [''];
    if (usesPlatform && (row === 'platform' ? rows : cols).length) tagged++;
    if (rows.length && cols.length) shown++;
    // Only increment colTotals when the paper actually belongs to at least one row, so seriesShare sums to 100%.
    if (rows.length) {
      for (const col of cols) colTotals[col] = (colTotals[col] ?? 0) + 1;
    }
    for (const r of rows) {
      if (taggedByRow && cols.length) taggedByRow[r] = (taggedByRow[r] ?? 0) + 1;
      rowTotals[r] = (rowTotals[r] ?? 0) + 1;
      let columns = buckets.get(r);
      if (!columns) { columns = new Map(); buckets.set(r, columns); }
      for (const col of cols) {
        let bucket = columns.get(col);
        if (!bucket) {
          bucket = { row: r, col, papers: 0, acc: makeBucketAcc() };
          columns.set(col, bucket);
        }
        bucket.papers++;
        for (const field of numericFields) {
          const n = measurements[field];
          if (n !== null && Number.isFinite(n) && n >= 1) {
            updateWelford(bucket.acc[field], n);
          }
        }
      }
    }
  }
  const cells = [...buckets.values()].flatMap(columns => [...columns.values()].map(bucket => {
    const authorsStats = finalizeAcc(bucket.acc.authors);
    const institutionsStats = finalizeAcc(bucket.acc.institutions);
    const locationsStats = finalizeAcc(bucket.acc.locations);
    return {
      row: bucket.row,
      col: bucket.col,
      papers: bucket.papers,
      authors: authorsStats?.mean ?? null,
      institutions: institutionsStats?.mean ?? null,
      locations: locationsStats?.mean ?? null,
      stats: {
        authors: authorsStats,
        institutions: institutionsStats,
        locations: locationsStats,
      },
    };
  }));
  return { cells, rowTotals, colTotals, papers: ids.length, shown, taggedByRow, platformTagged: usesPlatform ? tagged : undefined };
}
