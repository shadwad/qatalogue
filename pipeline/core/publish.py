"""What the build publishes beside serve.db, shared by the build steps, check_build.py and finalize_build.py."""
import json
import os
import sqlite3
from pathlib import Path

# PUBLIC_DIR in the environment points a trial build (on copies) at another folder, as SERVE_DB_PATH does for the database.
PUBLIC_DIR = os.environ.get('PUBLIC_DIR') or os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..', 'public'))

# The summaries the site loads first. build_default_summary.py writes each as <name>.tmp beside serve.db.tmp;
# finalize_build.py moves them into place together with the database.
DEFAULT_INSTITUTIONS = "default-institutions.json.gz"
DEFAULT_RESEARCHERS = "default-researchers.json.gz"
DEFAULT_SUMMARIES = (DEFAULT_INSTITUTIONS, DEFAULT_RESEARCHERS)

# The curated taxonomy, which finalize_build.py publishes in slim form for the site's sidebar (public/config/taxonomy.json).
TAXONOMY_PATH = Path(__file__).resolve().parents[2] / "data" / "taxonomy.json"


def export_public_taxonomy(tax, path: Path):
    """Slim copy of the taxonomy for the frontend sidebar (ids are what the API's topic filter takes)."""
    out = {'topics': [], 'platforms': []}
    for T in tax['topics']:
        out['topics'].append({
            'id': T['id'],
            'name': T['name'],
            'definition': T.get('definition', ''),
            'search_terms': T.get('search_terms', []),
            'subtopics': [
                {
                    'id': f"{T['id']}/{S['id']}",
                    'name': S['name'],
                    'definition': S.get('definition', ''),
                    'search_terms': S.get('search_terms', []),
                }
                for S in T['subtopics']
            ],
        })
    for P in tax.get('platforms', []):
        out['platforms'].append({'id': P['id'], 'name': P['name'], 'definition': P.get('definition', '')})
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    try:
        tmp.write_text(json.dumps(out, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
        os.replace(tmp, path)
    except BaseException:
        if tmp.exists():
            tmp.unlink()
        raise


class CompactError(Exception):
    """The database could not be made ready to serve."""


def compact_database(db_path: str) -> None:
    """Write the build's database out for serving: fold any write-ahead log back in, switch to the default rollback
    journal, VACUUM (tight pages for the server's memory map), then ANALYZE so the query planner's statistics describe
    the compacted file."""
    conn = sqlite3.connect(db_path, isolation_level=None)
    try:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        mode = conn.execute("PRAGMA journal_mode=DELETE").fetchone()[0]
        if mode != "delete":
            raise CompactError(f"could not switch {db_path} out of WAL mode (journal mode is {mode})")
        conn.execute("VACUUM")
        conn.execute("ANALYZE")
        conn.execute("PRAGMA optimize")
    finally:
        conn.close()
    for suffix in ("-wal", "-shm"):
        if os.path.exists(db_path + suffix):
            os.remove(db_path + suffix)


def not_compacted(db_path: str) -> str | None:
    """Why `db_path` is not ready to serve yet, or None once compact_database() has run on it."""
    if os.path.exists(db_path + "-wal"):
        return "it has a write-ahead log"
    conn = sqlite3.connect(f"{Path(db_path).resolve().as_uri()}?mode=ro", uri=True)
    try:
        if conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal":
            return "it is in WAL mode"
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'sqlite_stat1'").fetchone():
            return "it has no query planner statistics"
    finally:
        conn.close()
    return None
