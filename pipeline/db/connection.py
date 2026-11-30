"""Paths and connections for the pipeline's databases.

  staging.db    what the sources returned (import, enrichment) and what later steps decide from it (see init_db)
  api_cache.db  cached API responses (pipeline/clients/cache_store.py); `make cache-prune` trims it
  reference.db  offline reference data: the ROR dump, Retraction Watch and the arXiv OAI index. `make offline-data`
                refreshes it; `make archive` and `make cache-prune` leave it alone
  serve.db      what the site serves. A build writes serve.db.tmp, `make check` checks it and finalize_build.py moves it
                into place
"""
import atexit
from contextlib import contextmanager
import logging
from pathlib import Path
import sqlite3
import os
import threading

_DATA_DIR = os.path.join(os.path.dirname(__file__), '../../data')
STAGING_DB_PATH = os.environ.get("STAGING_DB_PATH", os.path.join(_DATA_DIR, 'staging.db'))
SERVE_DB_PATH = os.environ.get("SERVE_DB_PATH", os.path.join(_DATA_DIR, 'serve.db'))
CACHE_DB_PATH = os.environ.get("CACHE_DB_PATH", os.path.join(_DATA_DIR, 'api_cache.db'))
REFERENCE_DB_PATH = os.environ.get("REFERENCE_DB_PATH", os.path.join(_DATA_DIR, 'reference.db'))

SQLITE_TIMEOUT_SECONDS = 30
SQLITE_BUSY_TIMEOUT_MS = 30000


def _stat_file_id(path: str) -> tuple[int, int] | None:
    try:
        st = os.stat(path)
        return (st.st_dev, st.st_ino)
    except OSError:
        return None


class _Pool:
    """One reused connection per thread to one database file, opened again when the configured path changes or the file
    is replaced, plus a record of the schema tags already created on that file (so DDL runs once per file)."""

    def __init__(self, path_of, connect, on_open=None):
        self._path_of = path_of
        self._connect = connect
        self._on_open = on_open
        self._local = threading.local()
        self._lock = threading.Lock()
        self._conns: set[sqlite3.Connection] = set()
        self._schemas: set[tuple[str, tuple[int, int], str]] = set()

    def _state(self):
        loc = self._local
        if not hasattr(loc, "conn"):
            loc.conn, loc.path, loc.file_id, loc.depth = None, None, None, 0
        return loc

    def owns(self, conn) -> bool:
        return conn is not None and conn is self._state().conn

    def _forget(self, path: str) -> None:
        with self._lock:
            for key in [k for k in self._schemas if k[0] == path]:
                self._schemas.discard(key)

    def close_thread(self) -> None:
        st = self._state()
        if st.conn is not None:
            with self._lock:
                self._conns.discard(st.conn)
            try:
                st.conn.close()
            except sqlite3.Error:
                pass
        st.conn, st.path, st.file_id, st.depth = None, None, None, 0

    def close(self) -> None:
        """Close this thread's connection and forget the schema tags of the configured file."""
        resolved = os.path.abspath(self._path_of())
        self.close_thread()
        self._forget(resolved)

    def close_all(self) -> None:
        with self._lock:
            conns = list(self._conns)
            self._conns.clear()
            self._schemas.clear()
        for conn in conns:
            try:
                conn.close()
            except sqlite3.Error:
                pass
        st = self._state()
        st.conn, st.path, st.file_id, st.depth = None, None, None, 0

    def get(self) -> sqlite3.Connection:
        resolved = os.path.abspath(self._path_of())
        current_id = _stat_file_id(resolved)
        st = self._state()
        if st.conn is not None and st.path == resolved and current_id is not None and st.file_id == current_id:
            return st.conn
        # Path switched, file unlinked or replaced, or first use on this thread.
        prev_path = st.path
        self.close_thread()
        if prev_path:
            self._forget(prev_path)
        self._forget(resolved)
        conn = self._connect(resolved)
        st.conn, st.path, st.file_id, st.depth = conn, resolved, _stat_file_id(resolved), 0
        with self._lock:
            self._conns.add(conn)
        if self._on_open is not None:
            self._on_open(conn)
        return conn

    def is_initialized(self, conn, tag: str) -> bool:
        st = self._state()
        if conn is not st.conn or not st.path or st.file_id is None:
            return False
        with self._lock:
            return (st.path, st.file_id, tag) in self._schemas

    def mark_initialized(self, conn, tag: str) -> None:
        st = self._state()
        if conn is not st.conn or not st.path or st.file_id is None:
            return
        with self._lock:
            self._schemas.add((st.path, st.file_id, tag))

    def invalidate(self, tag: str | None = None) -> None:
        path = self._state().path or os.path.abspath(self._path_of())
        with self._lock:
            for key in [k for k in self._schemas if k[0] == path and (tag is None or k[2] == tag)]:
                self._schemas.discard(key)

    @contextmanager
    def session(self):
        """The thread's connection; the outermost session commits on a clean exit, any session rolls back on error."""
        conn = self.get()
        st = self._state()
        st.depth += 1
        try:
            yield conn
            if st.depth == 1 and conn.in_transaction:
                conn.commit()
        except Exception:
            if conn.in_transaction:
                conn.rollback()
            raise
        finally:
            st.depth = max(0, st.depth - 1)


def _connect_wal(path: str, cache_kib: int) -> sqlite3.Connection:
    conn = sqlite3.connect(path, timeout=SQLITE_TIMEOUT_SECONDS)
    conn.execute(f"PRAGMA busy_timeout={SQLITE_BUSY_TIMEOUT_MS};")
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    conn.execute(f"PRAGMA cache_size=-{cache_kib};")
    return conn


def get_staging_connection():
    conn = _connect_wal(STAGING_DB_PATH, 64000)
    conn.execute("PRAGMA temp_store=MEMORY;")
    return conn


def get_cache_connection():
    return _connect_wal(CACHE_DB_PATH, 32000)


def get_reference_connection():
    return _connect_wal(REFERENCE_DB_PATH, 32000)


# The build writes the next serve.db here; check_build.py checks it and finalize_build.py moves it over SERVE_DB_PATH.
SERVE_TMP_PATH = SERVE_DB_PATH + ".tmp"
_INITIAL_SERVE_TMP_PATH = SERVE_TMP_PATH


def serve_tmp_path() -> str:
    """Active staged build path; stays in sync if SERVE_DB_PATH or SERVE_TMP_PATH is monkeypatched."""
    if SERVE_TMP_PATH != _INITIAL_SERVE_TMP_PATH:
        return SERVE_TMP_PATH
    return SERVE_DB_PATH + ".tmp"


def connect_build(must_exist: bool = True) -> sqlite3.Connection:
    """The build's database (serve_tmp_path()). build_canonical_facts.py creates it (must_exist=False); every later
    build step adds to it and fails if it is missing. No build step writes into the live serve.db: that only changes
    when finalize_build.py moves a checked build over it.

    The file is thrown away whenever a build fails (the next build starts it afresh), so its writes skip the durability
    work: the rollback journal stays in memory and nothing waits for the disk. compact_build.py writes it out properly
    before the check."""
    tmp_path = serve_tmp_path()
    if must_exist and not os.path.exists(tmp_path):
        raise FileNotFoundError(f"{tmp_path} does not exist: run build_canonical_facts.py (make canonical) first")
    conn = sqlite3.connect(tmp_path, timeout=SQLITE_TIMEOUT_SECONDS)
    conn.execute(f"PRAGMA busy_timeout={SQLITE_BUSY_TIMEOUT_MS};")
    conn.execute("PRAGMA journal_mode=MEMORY;")
    conn.execute("PRAGMA synchronous=OFF;")
    conn.execute("PRAGMA cache_size=-64000;")
    conn.execute("PRAGMA temp_store=MEMORY;")
    return conn


@contextmanager
def _managed(conn: sqlite3.Connection):
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


@contextmanager
def open_staging():
    """Context manager over STAGING_DB_PATH that commits on clean exit and always closes."""
    with _managed(get_staging_connection()) as conn:
        yield conn


@contextmanager
def open_build(must_exist: bool = True):
    """Context manager over SERVE_TMP_PATH that commits on clean exit and always closes."""
    with _managed(connect_build(must_exist=must_exist)) as conn:
        yield conn


@contextmanager
def open_readonly(db_path):
    """Read-only SQLite connection that always closes on exit."""
    conn = sqlite3.connect(f"{Path(db_path).resolve().as_uri()}?mode=ro", uri=True, timeout=SQLITE_TIMEOUT_SECONDS)
    conn.execute(f"PRAGMA busy_timeout={SQLITE_BUSY_TIMEOUT_MS};")
    try:
        yield conn
    finally:
        conn.close()


def analyze_and_optimize(conn: sqlite3.Connection) -> None:
    """Refresh SQLite query-planner statistics for downstream pipeline queries."""
    conn.execute("ANALYZE")
    conn.execute("PRAGMA optimize")


# ── staging.db ───────────────────────────────────────────────────────────────────────────────────────────────────────

# PRAGMA user_version of a staging.db made by this code. init_db() brings an older file up to it once, and does nothing
# when the file is already there. Raise it, and add the step to _migrate_staging, whenever the schema below changes.
STAGING_SCHEMA_VERSION = 1

_STAGING_TABLES = """
    CREATE TABLE IF NOT EXISTS papers (
        paper_id TEXT PRIMARY KEY,
        title TEXT,
        year INTEGER,
        venue_id TEXT,
        venue_name TEXT,
        total_authors INTEGER,
        paper_score REAL,
        topics TEXT,
        doi TEXT,
        audit_status TEXT DEFAULT 'pending',
        publication_date TEXT,
        first_page TEXT,
        last_page TEXT,
        pmid TEXT,
        pmcid TEXT
    );
    CREATE TABLE IF NOT EXISTS authors (
        author_id TEXT PRIMARY KEY,
        name TEXT,
        orcid TEXT,
        canonical_author_id TEXT,
        orcid_latin_name TEXT            -- verified Latin name from ORCID Public API (/person)
    );
    -- Columns named openalex_* hold what OpenAlex returned and are written only by the import. Their working
    -- counterparts (ror, location_code) and canonical_inst_id are decisions: merge_entities.py restores the working
    -- columns from the openalex_* ones at the start of every run (pipeline/stages/reset.py) and decides them again.
    -- Rows no authorship's openalex_institution_id names (added by the merge from ROR, OpenAlex or the curated
    -- aliases) are removed by the same reset and added again by the run that needs them.
    CREATE TABLE IF NOT EXISTS institutions (
        inst_id TEXT PRIMARY KEY,
        ror TEXT,
        openalex_id TEXT,
        display_name TEXT,
        location_code TEXT,
        canonical_inst_id TEXT,
        openalex_ror TEXT,
        openalex_location_code TEXT
    );
    CREATE TABLE IF NOT EXISTS authorships (
        paper_id TEXT,
        author_id TEXT,
        raw_affiliation_string TEXT,     -- the author's affiliation as printed, as OpenAlex matched it to this institution
        openalex_institution_id TEXT,
        corrected_institution_id TEXT,
        score_share REAL,                -- unused: credit is computed at build time (build_canonical_facts.py)
        raw_affiliation_strings TEXT,    -- JSON list: every affiliation string printed for this author on this paper
        openalex_author_id TEXT,         -- the author as OpenAlex listed them; author_id is this unless an author was split
        raw_author_name TEXT,            -- author name as printed on the paper (fallback when display_name is 'Anonymous' or non-Latin)
        clean_affiliation_strings TEXT,  -- JSON list: clean CC0 affiliations backfilled for oversized (>15 inst) rows
        author_order INTEGER,            -- 0-based author position in OpenAlex authorships (for guarded positional alignment)
        openalex_location_codes TEXT,    -- JSON list: the ISO-2 codes OpenAlex gives each authorship
        clean_affiliation_rors TEXT,     -- JSON list: direct CC0 ROR IDs supplied by Crossref author affiliations
        UNIQUE(paper_id, author_id, openalex_institution_id)
    );
    -- What the import has fetched: one row per (venue, year), with the topic filter it was fetched with
    -- ('' for none), OpenAlex's count for that query, and how many papers were stored.
    CREATE TABLE IF NOT EXISTS fetch_shards (
        venue_id TEXT NOT NULL,
        year INTEGER NOT NULL,
        topic_filter TEXT NOT NULL,
        expected INTEGER NOT NULL,
        papers INTEGER NOT NULL,
        fetched_at TEXT NOT NULL,
        PRIMARY KEY (venue_id, year)
    );
    -- Decision table (pipeline/stages/duplicates.py): copies of a paper OpenAlex holds twice. Refilled by every
    -- `make dedupe`; the raw papers and authorships keep every copy.
    CREATE TABLE IF NOT EXISTS duplicate_papers (
        paper_id TEXT PRIMARY KEY,
        canonical_paper_id TEXT NOT NULL,
        doi TEXT
    );
    -- Decision table (pipeline/stages/duplicates.py): for a kept paper, the values its set-aside copies hold where the
    -- kept copy has none. The raw tables are never changed; readers see the combined values through the *_effective
    -- views below. Refilled with duplicate_papers.
    CREATE TABLE IF NOT EXISTS paper_coalesced (
        paper_id TEXT PRIMARY KEY,
        doi TEXT,
        publication_date TEXT,
        first_page TEXT,
        last_page TEXT,
        pmid TEXT,
        pmcid TEXT,
        abstract_openalex TEXT,
        abstract_crossref TEXT,
        abstract_fallback TEXT,
        canonical_doi TEXT,
        referenced_works TEXT,
        grants TEXT,
        reference_count INTEGER,
        is_retracted INTEGER,
        is_erratum_crossref INTEGER,
        arxiv_id TEXT,
        arxiv_title TEXT,
        arxiv_abstract TEXT,
        arxiv_primary TEXT,
        arxiv_categories TEXT,
        arxiv_title_match REAL,
        arxiv_status TEXT
    );

    -- Institutions recovered from the printed affiliation of an author row OpenAlex left without one
    -- (pipeline/stages/affiliations.py); a decision, refilled on every run.
    CREATE TABLE IF NOT EXISTS recovered_affiliations (
        paper_id TEXT NOT NULL,
        author_id TEXT NOT NULL,
        inst_id TEXT NOT NULL,
        raw_string TEXT,
        method TEXT NOT NULL,
        PRIMARY KEY (paper_id, author_id, inst_id)
    );
    -- Decision table (pipeline/stages/affiliations.py): (paper_id, author_id) pairs where OpenAlex
    -- attributed an implausible number of institutions (>15, e.g., an entire collaboration list onto
    -- a single author). Cleared by reset.py and refilled by merge_entities.py on every run.
    CREATE TABLE IF NOT EXISTS anomalous_affiliations (
        paper_id TEXT NOT NULL,
        author_id TEXT NOT NULL,
        institution_count INTEGER NOT NULL,
        reason TEXT NOT NULL,
        PRIMARY KEY (paper_id, author_id)
    );
    -- Decision table (pipeline/stages/pairwise_scoring.py): author records whose OpenAlex ORCID was
    -- identified as a corrupted coauthor-ORCID swap and cleared for downstream resolution and display.
    -- Cleared by reset.py and refilled by merge_entities.py on every run.
    CREATE TABLE IF NOT EXISTS cleared_orcids (
        author_id TEXT PRIMARY KEY,
        orcid TEXT NOT NULL,
        reason TEXT NOT NULL
    );

    -- Paper text & subject metadata (enrich_papers.py). Used for search and topic building, not displayed.
    CREATE TABLE IF NOT EXISTS paper_text (
        paper_id TEXT PRIMARY KEY,
        abstract_openalex TEXT,
        keywords TEXT,            -- JSON [[name, score], ...]
        concepts TEXT,            -- JSON [[id, name, level, score], ...]
        topics_detail TEXT,       -- JSON [{id, name, score, subfield, field, domain}, ...]
        openalex_status TEXT,     -- 'ok' | 'missing'
        openalex_fetched_at TEXT,
        arxiv_id TEXT,
        arxiv_title TEXT,
        arxiv_abstract TEXT,
        arxiv_primary TEXT,
        arxiv_categories TEXT,    -- JSON list, primary first
        arxiv_title_match REAL,   -- similarity of arXiv title to our title (0-1)
        arxiv_status TEXT,        -- 'ok' | 'missing' | 'mismatch'
        arxiv_fetched_at TEXT,
        work_type TEXT,           -- OpenAlex type (article, review, editorial, ...)
        work_type_crossref TEXT,
        is_retracted INTEGER,     -- 1 when retracted upstream (OpenAlex / Crossref / Retraction Watch)
        abstract_crossref TEXT,   -- Crossref abstract (build-time search/embedding only, never redistributed)
        abstract_fallback TEXT,   -- CC0 INSPIRE-HEP build-time abstract fallback (never redistributed)
        canonical_doi TEXT,       -- canonical publisher DOI resolved for repository DOIs (DataCite / OpenAIRE)
        reference_count INTEGER,  -- Crossref reference count (build-time article-type signal)
        referenced_works TEXT,    -- JSON list of OpenAlex referenced work IDs (bibliographic coupling)
        grants TEXT,              -- JSON list of normalized [funder, award_id] pairs (OpenAlex / Crossref)
        is_erratum_crossref INTEGER, -- 1 when Crossref update-to marks a correction/erratum/retraction
        crossref_fetched_at TEXT,
        inspire_fetched_at TEXT,
        datacite_fetched_at TEXT,
        openaire_fetched_at TEXT,
        arxiv_reverse_checked_at TEXT  -- when the reverse arXiv lookup (by DOI and title) last looked for this paper
    );
    -- One vector per paper, of its own text (embed_papers.mjs). text_hash lets reruns skip unchanged papers.
    CREATE TABLE IF NOT EXISTS paper_embeddings (
        paper_id TEXT PRIMARY KEY,
        model TEXT NOT NULL,
        text_hash TEXT NOT NULL,
        dim INTEGER NOT NULL,
        vec BLOB NOT NULL         -- little-endian float32, L2-normalised
    );
    -- A kept paper's vector of its combined text (with paper_coalesced), for the papers that have such values.
    -- Deduplication compares the copies' own vectors (paper_embeddings); everything after it reads
    -- paper_embeddings_effective.
    CREATE TABLE IF NOT EXISTS paper_embeddings_coalesced (
        paper_id TEXT PRIMARY KEY,
        model TEXT NOT NULL,
        text_hash TEXT NOT NULL,
        dim INTEGER NOT NULL,
        vec BLOB NOT NULL
    );
"""

_STAGING_INDEXES = """
    CREATE INDEX IF NOT EXISTS idx_authorships_author ON authorships(author_id);
    CREATE INDEX IF NOT EXISTS idx_authorships_paper ON authorships(paper_id);
    CREATE INDEX IF NOT EXISTS idx_authorships_inst_paper ON authorships(corrected_institution_id, openalex_institution_id, paper_id);
    CREATE UNIQUE INDEX IF NOT EXISTS idx_authorships_unique_inst
        ON authorships(paper_id, author_id, COALESCE(openalex_institution_id, ''));
    CREATE INDEX IF NOT EXISTS idx_papers_year ON papers(year);
    CREATE INDEX IF NOT EXISTS idx_papers_venue_year ON papers(venue_name, year);
    CREATE INDEX IF NOT EXISTS idx_papers_doi ON papers(doi);
    CREATE INDEX IF NOT EXISTS idx_authors_orcid ON authors(orcid);
    CREATE INDEX IF NOT EXISTS idx_authors_canonical ON authors(canonical_author_id);
    CREATE INDEX IF NOT EXISTS idx_inst_canonical ON institutions(canonical_inst_id);
    CREATE INDEX IF NOT EXISTS idx_paper_text_canonical_doi ON paper_text(canonical_doi);
    CREATE INDEX IF NOT EXISTS idx_paper_text_arxiv_id ON paper_text(arxiv_id);
"""

# The raw values with what a kept paper's set-aside copies add (paper_coalesced). Every step after `make dedupe` reads
# these; import, enrichment and dedupe itself read the raw tables.
_STAGING_VIEWS = """
    DROP VIEW IF EXISTS papers_effective;
    CREATE VIEW papers_effective AS
    SELECT p.paper_id, p.title, p.year, p.venue_id, p.venue_name, p.total_authors, p.topics,
           COALESCE(c.doi, p.doi) AS doi,
           COALESCE(c.publication_date, p.publication_date) AS publication_date,
           COALESCE(c.first_page, p.first_page) AS first_page,
           COALESCE(c.last_page, p.last_page) AS last_page,
           COALESCE(c.pmid, p.pmid) AS pmid,
           COALESCE(c.pmcid, p.pmcid) AS pmcid
    FROM papers p LEFT JOIN paper_coalesced c USING (paper_id);

    DROP VIEW IF EXISTS paper_text_effective;
    CREATE VIEW paper_text_effective AS
    SELECT p.paper_id,
           COALESCE(c.abstract_openalex, t.abstract_openalex) AS abstract_openalex,
           t.keywords, t.concepts, t.topics_detail, t.openalex_status, t.openalex_fetched_at,
           COALESCE(c.arxiv_id, t.arxiv_id) AS arxiv_id,
           COALESCE(c.arxiv_title, t.arxiv_title) AS arxiv_title,
           COALESCE(c.arxiv_abstract, t.arxiv_abstract) AS arxiv_abstract,
           COALESCE(c.arxiv_primary, t.arxiv_primary) AS arxiv_primary,
           COALESCE(c.arxiv_categories, t.arxiv_categories) AS arxiv_categories,
           COALESCE(c.arxiv_title_match, t.arxiv_title_match) AS arxiv_title_match,
           COALESCE(c.arxiv_status, t.arxiv_status) AS arxiv_status,
           t.arxiv_fetched_at, t.work_type, t.work_type_crossref,
           COALESCE(c.is_retracted, t.is_retracted) AS is_retracted,
           COALESCE(c.abstract_crossref, t.abstract_crossref) AS abstract_crossref,
           COALESCE(c.abstract_fallback, t.abstract_fallback) AS abstract_fallback,
           COALESCE(c.canonical_doi, t.canonical_doi) AS canonical_doi,
           COALESCE(c.reference_count, t.reference_count) AS reference_count,
           COALESCE(c.referenced_works, t.referenced_works) AS referenced_works,
           COALESCE(c.grants, t.grants) AS grants,
           COALESCE(c.is_erratum_crossref, t.is_erratum_crossref) AS is_erratum_crossref
    FROM papers p
    LEFT JOIN paper_text t ON t.paper_id = p.paper_id
    LEFT JOIN paper_coalesced c ON c.paper_id = p.paper_id;

    DROP VIEW IF EXISTS paper_embeddings_effective;
    CREATE VIEW paper_embeddings_effective AS
    SELECT e.paper_id,
           CASE WHEN c.paper_id IS NULL THEN e.model ELSE c.model END AS model,
           CASE WHEN c.paper_id IS NULL THEN e.text_hash ELSE c.text_hash END AS text_hash,
           CASE WHEN c.paper_id IS NULL THEN e.dim ELSE c.dim END AS dim,
           CASE WHEN c.paper_id IS NULL THEN e.vec ELSE c.vec END AS vec
    FROM paper_embeddings e LEFT JOIN paper_embeddings_coalesced c ON c.paper_id = e.paper_id;
"""

# Columns added to tables after they were first created, for staging files made before the schema was versioned.
_ADDED_COLUMNS = (
    ("papers", (("publication_date", "TEXT"), ("first_page", "TEXT"), ("last_page", "TEXT"), ("pmid", "TEXT"),
                ("pmcid", "TEXT"))),
    ("authors", (("orcid_latin_name", "TEXT"),)),
    ("institutions", (("openalex_ror", "TEXT"), ("openalex_location_code", "TEXT"))),
    ("paper_text", (("arxiv_id", "TEXT"), ("work_type", "TEXT"), ("work_type_crossref", "TEXT"),
                    ("is_retracted", "INTEGER"), ("abstract_crossref", "TEXT"), ("abstract_fallback", "TEXT"),
                    ("canonical_doi", "TEXT"), ("reference_count", "INTEGER"), ("referenced_works", "TEXT"),
                    ("grants", "TEXT"), ("is_erratum_crossref", "INTEGER"), ("crossref_fetched_at", "TEXT"),
                    ("inspire_fetched_at", "TEXT"), ("datacite_fetched_at", "TEXT"), ("openaire_fetched_at", "TEXT"),
                    ("arxiv_reverse_checked_at", "TEXT"))),
    ("authorships", (("raw_affiliation_strings", "TEXT"), ("openalex_author_id", "TEXT"), ("raw_author_name", "TEXT"),
                     ("clean_affiliation_strings", "TEXT"), ("author_order", "INTEGER"),
                     ("openalex_location_codes", "TEXT"), ("clean_affiliation_rors", "TEXT"))),
)


def _migrate_staging(c: sqlite3.Cursor) -> None:
    """Bring a staging file without a schema version (made before versioning, or empty) to version 1."""
    c.executescript(_STAGING_TABLES)
    added_now = set()
    for table, added in _ADDED_COLUMNS:
        cols = {r[1] for r in c.execute(f"PRAGMA table_info({table})")}
        for col, col_type in added:
            if col not in cols:
                c.execute(f"ALTER TABLE {table} ADD COLUMN {col} {col_type}")
                added_now.add((table, col))
    # Objects older versions made and nothing uses any more.
    c.executescript("""
        DROP TABLE IF EXISTS rejected_merges;
        DROP TABLE IF EXISTS data_revision;
        DROP INDEX IF EXISTS idx_authorships_raw_affil;
    """)
    # Copies of a row older imports wrote twice for an author without an institution, which the unique index refuses.
    c.execute("""
        DELETE FROM authorships
        WHERE rowid NOT IN (
            SELECT MIN(rowid) FROM authorships GROUP BY paper_id, author_id, COALESCE(openalex_institution_id, '')
        )
    """)
    # Rows imported before the openalex_* columns existed. A split author's id is the original plus "_split_<n>".
    if ("authorships", "openalex_author_id") in added_now:
        c.execute("""UPDATE authorships SET openalex_author_id = CASE WHEN instr(author_id, '_split_') > 0
                     THEN substr(author_id, 1, instr(author_id, '_split_') - 1) ELSE author_id END""")
    # OpenAlex's own values were not kept apart before, so the working values (which earlier merges may have changed)
    # are the best record of them; `make import ARGS=--refresh` replaces them with what OpenAlex returns.
    if ("institutions", "openalex_location_code") in added_now:
        c.execute("UPDATE institutions SET openalex_ror = ror, openalex_location_code = location_code "
                  "WHERE inst_id IN (SELECT openalex_institution_id FROM authorships)")
    c.executescript(_STAGING_INDEXES)
    c.executescript(_STAGING_VIEWS)


def init_db():
    """Create staging's tables, or bring an older staging file up to STAGING_SCHEMA_VERSION. A no-op on a current file."""
    with open_staging() as conn:
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        if version == STAGING_SCHEMA_VERSION:
            return
        if version > STAGING_SCHEMA_VERSION:
            raise RuntimeError(f"{STAGING_DB_PATH} has schema version {version}, newer than this code "
                               f"({STAGING_SCHEMA_VERSION}); update the code or use another STAGING_DB_PATH")
        _migrate_staging(conn.cursor())
        conn.execute(f"PRAGMA user_version = {STAGING_SCHEMA_VERSION}")


# ── api_cache.db ─────────────────────────────────────────────────────────────────────────────────────────────────────

CACHE_TABLES_ALLOWED = frozenset({"api_cache", "ror_api_cache"})
_cache_pool = _Pool(lambda: CACHE_DB_PATH, lambda path: _connect_wal(path, 32000))


def close_cache_connection() -> None:
    """Close this thread's pooled connection to CACHE_DB_PATH and forget its schema tags."""
    _cache_pool.close()


@contextmanager
def open_cache():
    """This thread's reused connection to CACHE_DB_PATH. It is opened again when CACHE_DB_PATH changes or the file is
    deleted or replaced; the outermost use commits when a write is pending, and any use rolls back on error."""
    with _cache_pool.session() as conn:
        yield conn


def is_cache_schema_initialized(conn: sqlite3.Connection, tag: str) -> bool:
    """True when `conn` is this thread's pooled cache or reference connection and `tag` was created on its file."""
    return _cache_pool.is_initialized(conn, tag) or _reference_pool.is_initialized(conn, tag)


def mark_cache_schema_initialized(conn: sqlite3.Connection, tag: str) -> None:
    """Record that schema `tag` has been created on the file of this pooled connection."""
    _cache_pool.mark_initialized(conn, tag)
    _reference_pool.mark_initialized(conn, tag)


def invalidate_cache_schema(conn: sqlite3.Connection | None = None, tag: str | None = None) -> None:
    """Forget the created-schema record (all tags, or one `tag`) of the pooled connection `conn` (default: the cache)."""
    if conn is not None and _reference_pool.owns(conn):
        _reference_pool.invalidate(tag)
    elif conn is None or _cache_pool.owns(conn):
        _cache_pool.invalidate(tag)


def ensure_cache_table(conn: sqlite3.Connection, table: str) -> None:
    """Create/migrate ``api_cache`` or ``ror_api_cache`` (and its partial miss index) once per DB file."""
    if table not in CACHE_TABLES_ALLOWED:
        raise ValueError(f"Unsupported cache table: {table!r}")
    tag = f"table:{table}"
    if is_cache_schema_initialized(conn, tag):
        return
    conn.execute(f"CREATE TABLE IF NOT EXISTS {table} (url TEXT PRIMARY KEY, response TEXT, fetched_at TEXT)")
    cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
    if "fetched_at" not in cols:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN fetched_at TEXT")
    conn.execute(
        f"CREATE INDEX IF NOT EXISTS idx_{table}_miss_fetched ON {table}(fetched_at) WHERE response IS NULL"
    )
    mark_cache_schema_initialized(conn, tag)


def init_cache_db():
    with open_cache() as conn:
        for table in ("api_cache", "ror_api_cache"):
            ensure_cache_table(conn, table)


# ── reference.db ─────────────────────────────────────────────────────────────────────────────────────────────────────

_ROR_TABLES_DDL = """
    -- Offline CC0 ROR v2 bulk dump (pipeline/clients/ror_client.py): replaces thousands of individual HTTP lookups.
    CREATE TABLE IF NOT EXISTS ror_organizations (
        ror_id TEXT PRIMARY KEY,
        status TEXT,
        location_code TEXT,
        lat REAL,
        lng REAL,
        city TEXT,
        display_name TEXT,
        record TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS ror_names (
        norm_name TEXT NOT NULL,
        ror_id TEXT NOT NULL,
        is_acronym INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (norm_name, ror_id, is_acronym)
    ) WITHOUT ROWID;
    CREATE TABLE IF NOT EXISTS ror_domains (
        domain TEXT NOT NULL,
        ror_id TEXT NOT NULL,
        PRIMARY KEY (domain, ror_id)
    ) WITHOUT ROWID;
    CREATE TABLE IF NOT EXISTS ror_dump_meta (
        key TEXT PRIMARY KEY,
        value TEXT
    );
"""

_RETRACTION_WATCH_DDL = """
    -- Offline Crossref Retraction Watch bulk CSV index.
    CREATE TABLE IF NOT EXISTS retraction_watch (
        doi TEXT PRIMARY KEY,
        nature TEXT NOT NULL,
        reason TEXT,
        retraction_date TEXT
    );
    CREATE TABLE IF NOT EXISTS retraction_watch_meta (
        key TEXT PRIMARY KEY,
        value TEXT
    );
"""

_ARXIV_TABLES_DDL = """
    -- Offline CC0 arXiv OAI-PMH metadata index (instant verification & DOI/title reverse lookup).
    CREATE TABLE IF NOT EXISTS arxiv_records (
        arxiv_id TEXT PRIMARY KEY,
        doi TEXT,
        norm_title TEXT,
        title TEXT,
        abstract TEXT,
        primary_cat TEXT,
        categories TEXT,
        authors TEXT,
        author_affiliations TEXT,
        updated TEXT
    );
    CREATE INDEX IF NOT EXISTS idx_arxiv_records_doi ON arxiv_records(doi);
    CREATE INDEX IF NOT EXISTS idx_arxiv_records_norm_title ON arxiv_records(norm_title);
    CREATE TABLE IF NOT EXISTS arxiv_dump_meta (
        key TEXT PRIMARY KEY,
        value TEXT
    );
"""

# Reference tables that older versions kept in api_cache.db, with the columns copied from there.
_LEGACY_REFERENCE_TABLES = (
    ("ror_organizations", "ror_id, status, location_code, lat, lng, city, display_name, record"),
    ("ror_names", "norm_name, ror_id, is_acronym"),
    ("ror_domains", "domain, ror_id"),
    ("ror_dump_meta", "key, value"),
    ("retraction_watch", "doi, nature, reason, retraction_date"),
    ("retraction_watch_meta", "key, value"),
    ("arxiv_records", "arxiv_id, doi, norm_title, title, abstract, primary_cat, categories, authors, author_affiliations, updated"),
    ("arxiv_dump_meta", "key, value"),
)


def _move_legacy_reference_tables(conn: sqlite3.Connection) -> None:
    """Move the reference tables an api_cache.db made by an older version still holds into reference.db (once per file;
    `make cache-prune` then gives the space back). A failure is logged and left for the next run: the reference data can
    always be downloaded again with `make offline-data`."""
    cache_path = os.path.abspath(CACHE_DB_PATH)
    if not os.path.exists(cache_path) or cache_path == os.path.abspath(REFERENCE_DB_PATH):
        return
    try:
        probe = sqlite3.connect(f"{Path(cache_path).as_uri()}?mode=ro", uri=True, timeout=SQLITE_TIMEOUT_SECONDS)
        try:
            legacy = {r[0] for r in probe.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        finally:
            probe.close()
    except sqlite3.Error:
        return
    found = [(t, cols) for t, cols in _LEGACY_REFERENCE_TABLES if t in legacy]
    if not found:
        return
    log = logging.getLogger("pipeline.db")
    try:
        for ddl in (_ROR_TABLES_DDL, _RETRACTION_WATCH_DDL, _ARXIV_TABLES_DDL):
            conn.executescript(ddl)
        conn.commit()
        conn.execute("ATTACH DATABASE ? AS legacy", (cache_path,))
        try:
            legacy_cols = {t: {r[1] for r in conn.execute(f"PRAGMA legacy.table_info({t})")} for t, _ in found}
            conn.execute("BEGIN")
            for table, cols in found:
                if conn.execute(f"SELECT 1 FROM main.{table} LIMIT 1").fetchone():
                    continue  # reference.db already has its own copy
                chosen = [c.strip() for c in cols.split(",")]
                select = ", ".join(c if c in legacy_cols[table] else f"NULL AS {c}" for c in chosen)
                conn.execute(f"INSERT OR REPLACE INTO main.{table} ({cols}) SELECT {select} FROM legacy.{table}")
            for table, _ in found:
                conn.execute(f"DROP TABLE legacy.{table}")
            conn.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.execute("DETACH DATABASE legacy")
    except sqlite3.Error as error:
        log.warning(f"Could not move the reference tables from {cache_path} to {REFERENCE_DB_PATH} ({error}); "
                    "they stay where they are until the next run")
        return
    log.info(f"Moved {', '.join(t for t, _ in found)} from {cache_path} to {REFERENCE_DB_PATH}; "
             "`make cache-prune` gives the space back")


_reference_pool = _Pool(lambda: REFERENCE_DB_PATH, lambda path: _connect_wal(path, 32000),
                        on_open=_move_legacy_reference_tables)


def close_reference_connection() -> None:
    """Close this thread's pooled connection to REFERENCE_DB_PATH and forget its schema tags."""
    _reference_pool.close()


def close_all_cache_connections() -> None:
    """Close every pooled cache and reference connection across threads (registered via atexit)."""
    _cache_pool.close_all()
    _reference_pool.close_all()


atexit.register(close_all_cache_connections)


@contextmanager
def open_reference():
    """This thread's reused connection to REFERENCE_DB_PATH, with the same rules as open_cache()."""
    with _reference_pool.session() as conn:
        yield conn


def reference_tables(conn: sqlite3.Connection) -> set[str]:
    """Names of the tables in a reference.db connection."""
    return {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}


def ensure_ror_tables(conn: sqlite3.Connection) -> None:
    """Create the offline ROR bulk-dump tables once per reference.db file."""
    if is_cache_schema_initialized(conn, "ror_tables"):
        return
    conn.executescript(_ROR_TABLES_DDL)
    mark_cache_schema_initialized(conn, "ror_tables")


def ensure_retraction_watch_tables(conn: sqlite3.Connection) -> None:
    """Create the offline Retraction Watch tables once per reference.db file."""
    if is_cache_schema_initialized(conn, "retraction_watch_tables"):
        return
    conn.executescript(_RETRACTION_WATCH_DDL)
    mark_cache_schema_initialized(conn, "retraction_watch_tables")


def ensure_arxiv_tables(conn: sqlite3.Connection) -> None:
    """Create/migrate the offline arXiv OAI-PMH tables once per reference.db file."""
    if is_cache_schema_initialized(conn, "arxiv_tables"):
        return
    conn.executescript(_ARXIV_TABLES_DDL)
    ax_cols = {r[1] for r in conn.execute("PRAGMA table_info(arxiv_records)")}
    if "author_affiliations" not in ax_cols:
        conn.execute("ALTER TABLE arxiv_records ADD COLUMN author_affiliations TEXT")
    mark_cache_schema_initialized(conn, "arxiv_tables")


def init_reference_db():
    with open_reference() as conn:
        ensure_ror_tables(conn)
        ensure_retraction_watch_tables(conn)
        ensure_arxiv_tables(conn)
