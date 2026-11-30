import Database from 'better-sqlite3';
import fs from 'fs';
import path from 'path';
import { projectRoot } from './paths';
import { SCHEMA_VERSION } from './schemaVersion';

export { SCHEMA_VERSION };

export const dbPath = path.resolve(
  process.env.DB_PATH || path.join(projectRoot, 'data', 'serve.db'),
);

type Db = ReturnType<typeof Database>;

/**
 * The served database. The pipeline replaces serve.db wholesale (finalize_build.py moves the new file over the old), so a
 * connection opened at startup would keep reading the old file for as long as the server runs. getDb() returns one
 * handle that always reads the file as it is now: at most once a second it checks whether the file was replaced and, if
 * so, opens the new one, closes the old one and runs the callbacks registered with onDatabaseChange, which empty every
 * cache built from the old data. Routes keep their `const db = getDb()`.
 */
const CHECK_EVERY_MS = 1000;
// A file whose schema version is not SCHEMA_VERSION is refused: at startup with an error, and when it replaces the served
// file by keeping the previous one.
let current: Db | null = null;
let identity = '';
let refused = '';
let generated = new Date(0);
let generation = 0;
let lastCheck = 0;
const listeners: Array<() => void> = [];

const NON_NFKD_LATIN_DB: Record<string, string> = {
  ø: 'o', ł: 'l', ß: 'ss', đ: 'd', ð: 'd', æ: 'ae', œ: 'oe', þ: 'th', ı: 'i', ħ: 'h',
};
const NON_NFKD_RE_DB = /[øłßđðæœþıħ]/g;

function foldSearchSql(value: unknown): string {
  if (value === null || value === undefined) return '';
  return String(value)
    .toLowerCase()
    .replace(NON_NFKD_RE_DB, ch => NON_NFKD_LATIN_DB[ch] ?? ch)
    .normalize('NFKD')
    .replace(/[\u0300-\u036f]/g, '');
}

/** Runs `fn` after the server has switched to a new serve.db (not on the first connection). */
export function onDatabaseChange(fn: () => void): void {
  listeners.push(fn);
}

/** Monotonic count of database replacements since startup. */
export function databaseGeneration(): number {
  refresh();
  return generation;
}

/** When the database being served was built (the file's modification time). */
export function databaseGeneratedAt(): Date {
  refresh();
  return generated;
}

function schemaVersionOf(conn: Db): number {
  try {
    const row = conn.prepare('SELECT schema_version FROM performance_summary_meta LIMIT 1').get() as { schema_version?: unknown } | undefined;
    return typeof row?.schema_version === 'number' ? row.schema_version : 0;
  } catch {
    return 0;
  }
}

function configureReadonlyConnection(conn: Db): void {
  conn.pragma('temp_store = MEMORY');
  conn.pragma('cache_size = -65536');
  conn.pragma('mmap_size = 536870912');
  conn.function('fold_search', { deterministic: true }, foldSearchSql);
  conn.function('log1p', { deterministic: true }, (x: unknown) => {
    const n = Number(x);
    return Number.isFinite(n) && n > 0 ? Math.log1p(n) : 0;
  });
}

function refresh(): void {
  const now = Date.now();
  if (current && now - lastCheck < CHECK_EVERY_MS) return;
  lastCheck = now;
  let stat: fs.Stats;
  try {
    stat = fs.statSync(dbPath);
  } catch (error) {
    if (current) return; // mid-swap or removed: keep serving what is open
    const detail = error instanceof Error ? error.message : String(error);
    throw new Error(`Failed to connect to SQLite database at ${dbPath}: ${detail}`);
  }
  const id = `${stat.ino}:${stat.size}:${stat.mtimeMs}`;
  if (current && (id === identity || id === refused)) return;
  let next: Db;
  try {
    next = new Database(dbPath, { readonly: true });
    try {
      configureReadonlyConnection(next);
    } catch (pragmaError) {
      next.close();
      throw pragmaError;
    }
  } catch (error) {
    const detail = error instanceof Error ? error.message : String(error);
    if (current) {
      console.warn(`Could not open the replaced database yet (${detail}); still serving the previous one`);
      return; // identity is unchanged, so the next check tries again
    }
    throw new Error(`Failed to connect to SQLite database at ${dbPath}: ${detail}`);
  }
  const version = schemaVersionOf(next);
  if (version !== SCHEMA_VERSION) {
    next.close();
    const message = `${dbPath} has schema version ${version}; this server reads version ${SCHEMA_VERSION}. Rebuild it with \`make all\` (or run the server that matches it).`;
    if (!current) throw new Error(message);
    refused = id; // ask again only when the file changes
    console.warn(`${message} Still serving the previous database.`);
    return;
  }
  const previous = current;
  current = next;
  identity = id;
  refused = '';
  generated = stat.mtime;
  if (!previous) {
    console.log('Connected to SQLite database at', dbPath);
    return;
  }
  generation += 1;
  try {
    previous.close();
  } catch (error) {
    console.warn('Failed to close previous database handle:', error);
  }
  console.log('Database replaced; reloaded', dbPath);
  for (const fn of listeners) {
    try { fn(); } catch (error) { console.error('Cache reset after a database change failed:', error); }
  }
}

const handle = new Proxy({} as Db, {
  get(_target, property) {
    refresh();
    const value: unknown = Reflect.get(current as Db, property);
    return typeof value === 'function' ? value.bind(current) : value;
  },
});

/** Looks for a replaced file now (at most once a second). Called on every API request, so that a response served from a
 * cache, which never touches the database, still notices a new build. */
export function checkDatabase(): void {
  refresh();
}

export function getDb(): Db {
  refresh(); // the first call connects, and fails loudly when it cannot
  return handle;
}

/** Closes the active database handle cleanly for shutdown or test teardown. */
export function closeDb(): void {
  const prev = current;
  current = null;
  identity = '';
  refused = '';
  lastCheck = 0;
  if (!prev) return;
  try {
    prev.close();
  } catch (error) {
    console.warn('Failed to close SQLite database handle:', error);
  }
}
