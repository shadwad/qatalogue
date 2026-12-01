/**
 * Placeholder authors ("Anonymous", …) and suppressed researchers, flagged by the pipeline (authors.is_placeholder = 1).
 * They still count towards total institution scores, but are not listed as researchers or counted in faculty denominators.
 * Uses the partial index `idx_authors_placeholder ON authors(author_id) WHERE is_placeholder = 1` via constant-size
 * `NOT EXISTS` predicates instead of inlining thousands of literal IDs into every SQL statement.
 */

/** Guards against SQLite resolving unqualified names to the inner `authors _p` alias. */
function requireQualifiedColumn(column: string): string {
  if (!column.includes('.')) {
    throw new Error(`Placeholder predicate requires a table-qualified column (e.g. "apf.author_id"), got "${column}"`);
  }
  return column;
}

/** SQL boolean predicate true when `<column>` refers to a named (non-placeholder) author. */
export function namedCondition(column: string): string {
  const col = requireQualifiedColumn(column);
  return `NOT EXISTS (SELECT 1 FROM authors _p WHERE _p.author_id = ${col} AND _p.is_placeholder = 1)`;
}

/** `AND NOT EXISTS (... is_placeholder = 1)`: leaves placeholder authors out. */
export function excludePlaceholders(column: string): string {
  return ` AND ${namedCondition(column)}`;
}

/** COUNT(DISTINCT <column>) that ignores placeholder authors (for faculty counts). */
export function namedAuthorCount(column: string): string {
  const col = requireQualifiedColumn(column);
  return `COUNT(DISTINCT CASE WHEN EXISTS (SELECT 1 FROM authors _p WHERE _p.author_id = ${col} AND _p.is_placeholder = 1) THEN NULL ELSE ${col} END)`;
}
