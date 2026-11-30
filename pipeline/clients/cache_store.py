"""Shared TTL-aware JSON response cache over ``api_cache.db``.

Stores ``fetched_at`` timestamps alongside cached API responses so cached ``None`` (404 / not-found)
misses automatically expire after ``DEFAULT_MISS_TTL_DAYS`` (default 21 days) while positive hits
remain cached unless explicitly bypassed or given a finite ``ttl_days``.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from pipeline.db import connection as db_conn

DEFAULT_MISS_TTL_DAYS = 21
VALID_CACHE_TABLES = frozenset({"api_cache", "ror_api_cache"})
_ROR_PROFILE_URL_RE = re.compile(r"^https?://api\.ror\.org/(?:v2/)?organizations/([^/?#]+)/?$")


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _format_ts(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def _parse_ts(raw: str | None) -> datetime | None:
    if not raw:
        return None
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def ensure_cache_table(conn: sqlite3.Connection, table: str = "api_cache", *, force: bool = False) -> None:
    """Create the cache table if needed and migrate legacy tables missing ``fetched_at`` (cached per DB file)."""
    if table not in VALID_CACHE_TABLES:
        raise ValueError(f"Unsupported cache table {table!r}; expected one of {sorted(VALID_CACHE_TABLES)}")
    if force:
        db_conn.invalidate_cache_schema(conn, f"table:{table}")
    db_conn.ensure_cache_table(conn, table)


def get_cached(
    url: str,
    *,
    table: str = "api_cache",
    miss_ttl_days: int | None = DEFAULT_MISS_TTL_DAYS,
    ttl_days: int | None = None,
    bypass: bool = False,
    expire_legacy_misses: bool = False,
    now: datetime | None = None,
) -> tuple[bool, Any]:
    """Return ``(hit, value)`` for ``url`` in ``api_cache.db``.

    ``value`` may be ``None`` when ``hit`` is ``True`` (a fresh cached 404 / miss).
    Returns ``(False, None)`` when absent, corrupt, bypassed, or expired.
    """
    if bypass or not url:
        return False, None
    if table not in VALID_CACHE_TABLES:
        raise ValueError(f"Unsupported cache table {table!r}")
    ref_now = now or _utc_now()
    try:
        with db_conn.open_cache() as conn:
            ensure_cache_table(conn, table)
            try:
                row = conn.execute(
                    f"SELECT response, fetched_at FROM {table} WHERE url = ?",
                    (url,),
                ).fetchone()
            except sqlite3.OperationalError:
                db_conn.invalidate_cache_schema(conn, f"table:{table}")
                ensure_cache_table(conn, table, force=True)
                row = conn.execute(
                    f"SELECT response, fetched_at FROM {table} WHERE url = ?",
                    (url,),
                ).fetchone()
    except sqlite3.OperationalError:
        return False, None

    if not row:
        return False, None
    raw_resp, raw_ts = row
    fetched_dt = _parse_ts(raw_ts)

    if raw_resp is None:
        if miss_ttl_days is not None:
            if fetched_dt is None:
                if expire_legacy_misses:
                    return False, None
            elif ref_now - fetched_dt > timedelta(days=miss_ttl_days):
                return False, None
        return True, None

    if ttl_days is not None and fetched_dt is not None:
        if ref_now - fetched_dt > timedelta(days=ttl_days):
            return False, None

    try:
        return True, json.loads(raw_resp)
    except (TypeError, json.JSONDecodeError):
        return False, None


def set_cached(
    url: str,
    value: Any,
    *,
    table: str = "api_cache",
    now: datetime | None = None,
) -> None:
    """Persist ``value`` (JSON-serializable dict/list/scalar, or ``None`` for a miss) with a UTC timestamp."""
    if not url:
        return
    if table not in VALID_CACHE_TABLES:
        raise ValueError(f"Unsupported cache table {table!r}")
    payload = json.dumps(value, ensure_ascii=False) if value is not None else None
    ts = _format_ts(now or _utc_now())
    with db_conn.open_cache() as conn:
        ensure_cache_table(conn, table)
        try:
            conn.execute(
                f"INSERT OR REPLACE INTO {table} (url, response, fetched_at) VALUES (?, ?, ?)",
                (url, payload, ts),
            )
        except sqlite3.OperationalError:
            db_conn.invalidate_cache_schema(conn, f"table:{table}")
            ensure_cache_table(conn, table, force=True)
            conn.execute(
                f"INSERT OR REPLACE INTO {table} (url, response, fetched_at) VALUES (?, ?, ?)",
                (url, payload, ts),
            )


def _db_total_bytes(path: str) -> int:
    total = 0
    for suffix in ("", "-wal", "-shm"):
        p = path + suffix
        if os.path.exists(p):
            total += os.path.getsize(p)
    return total


def _ror_ids_in_dump(rids: list[str]) -> set[str]:
    """The ids among ``rids`` the ROR dump in reference.db holds (read-only; no file is created)."""
    path = db_conn.REFERENCE_DB_PATH
    if not rids or not os.path.exists(path):
        return set()
    ref = sqlite3.connect(f"{Path(path).resolve().as_uri()}?mode=ro", uri=True, timeout=db_conn.SQLITE_TIMEOUT_SECONDS)
    try:
        if "ror_organizations" not in db_conn.reference_tables(ref):
            return set()
        present: set[str] = set()
        for i in range(0, len(rids), 500):
            chunk = rids[i:i + 500]
            marks = ",".join("?" * len(chunk))
            present.update(r[0] for r in ref.execute(f"SELECT ror_id FROM ror_organizations WHERE ror_id IN ({marks})", chunk))
        return present
    finally:
        ref.close()


def _superseded_ror_profile_urls(conn: sqlite3.Connection) -> list[str]:
    """Return the ``ror_api_cache`` organization-profile URLs (in ``conn``, an api_cache.db connection) whose
    organization the ROR dump in reference.db already holds."""
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if "ror_api_cache" not in tables:
        return []

    rows = conn.execute(
        "SELECT url FROM ror_api_cache "
        "WHERE (url LIKE 'https://api.ror.org/organizations/%' "
        "   OR url LIKE 'https://api.ror.org/v2/organizations/%') "
        "  AND url NOT LIKE '%?%'"
    ).fetchall()
    url_to_rid: list[tuple[str, str]] = []
    for (url,) in rows:
        m = _ROR_PROFILE_URL_RE.match(url or "")
        if m:
            url_to_rid.append((url, m.group(1)))
    if not url_to_rid:
        return []

    rids = sorted({rid for _, rid in url_to_rid})
    present = _ror_ids_in_dump(rids)
    if not present and "ror_organizations" in tables:
        for i in range(0, len(rids), 500):
            chunk = rids[i:i + 500]
            marks = ",".join("?" * len(chunk))
            present.update(
                r[0] for r in conn.execute(f"SELECT ror_id FROM ror_organizations WHERE ror_id IN ({marks})", chunk)
            )
    return [url for url, rid in url_to_rid if rid in present]


def drop_superseded_ror_profiles() -> int:
    """Delete the cached ROR API profiles the ROR dump now holds (run after a new dump loads). Returns how many."""
    if not os.path.exists(db_conn.CACHE_DB_PATH):
        return 0
    with db_conn.open_cache() as conn:
        urls = _superseded_ror_profile_urls(conn)
        return _delete_urls(conn, "ror_api_cache", urls) if urls else 0


def _expired_miss_urls(
    conn: sqlite3.Connection,
    table: str,
    *,
    miss_ttl_days: int,
    drop_legacy_misses: bool,
    ref_now: datetime,
) -> list[str]:
    """Return ``response IS NULL`` URLs in ``table`` whose TTL has expired."""
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if table not in tables:
        return []
    cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
    if "fetched_at" not in cols:
        if not drop_legacy_misses:
            return []
        return [r[0] for r in conn.execute(f"SELECT url FROM {table} WHERE response IS NULL")]

    cutoff = timedelta(days=miss_ttl_days)
    # Use the partial index on (fetched_at) WHERE response IS NULL with a 1-day-padded ISO upper bound
    # so arbitrary timezone offsets (Z vs +00:00 vs +/-HH:MM) are never missed before exact Python check.
    padded_upper = _format_ts(ref_now - cutoff + timedelta(days=1))
    expired: list[str] = []
    for url, raw_ts in conn.execute(
        f"SELECT url, fetched_at FROM {table} WHERE response IS NULL AND fetched_at IS NOT NULL AND fetched_at <= ?",
        (padded_upper,),
    ):
        dt = _parse_ts(raw_ts)
        if dt is not None and ref_now - dt > cutoff:
            expired.append(url)
    if drop_legacy_misses:
        for (url,) in conn.execute(f"SELECT url FROM {table} WHERE response IS NULL AND fetched_at IS NULL"):
            expired.append(url)
    return expired


def _delete_urls(conn: sqlite3.Connection, table: str, urls: list[str]) -> int:
    deleted = 0
    for i in range(0, len(urls), 500):
        chunk = urls[i:i + 500]
        marks = ",".join("?" * len(chunk))
        cur = conn.execute(f"DELETE FROM {table} WHERE url IN ({marks})", chunk)
        deleted += cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
    return deleted


def prune_cache(
    *,
    miss_ttl_days: int = DEFAULT_MISS_TTL_DAYS,
    drop_legacy_misses: bool = False,
    vacuum: bool = True,
    dry_run: bool = False,
    now: datetime | None = None,
) -> dict[str, int]:
    """Prune superseded ROR profile rows and expired negative misses from ``api_cache.db``.

    Preserves non-superseded ``ror_api_cache`` entries (such as ``?affiliation=`` queries and any ROR
    IDs absent from the ROR dump), preserves positive hits and fresh misses, and runs
    ``ANALYZE`` + ``PRAGMA optimize`` + ``VACUUM`` when ``dry_run`` is False.
    """
    cache_path = db_conn.CACHE_DB_PATH
    if not os.path.exists(cache_path):
        return {
            "superseded_ror_profiles": 0,
            "expired_api_misses": 0,
            "expired_ror_misses": 0,
            "bytes_before": 0,
            "bytes_after": 0,
        }

    ref_now = now or _utc_now()
    if not dry_run:
        # Opening reference.db moves any reference tables an older api_cache.db still holds out of it, so the VACUUM
        # below gives their space back.
        db_conn.init_reference_db()
    bytes_before = _db_total_bytes(cache_path)

    # Close any pooled handle before maintenance/VACUUM so no other connection holds a WAL lock.
    db_conn.close_cache_connection()
    conn = sqlite3.connect(cache_path, timeout=10, isolation_level=None)
    try:
        superseded_ror = _superseded_ror_profile_urls(conn)
        expired_api = _expired_miss_urls(
            conn, "api_cache",
            miss_ttl_days=miss_ttl_days,
            drop_legacy_misses=drop_legacy_misses,
            ref_now=ref_now,
        )
        superseded_set = set(superseded_ror)
        expired_ror = [
            u for u in _expired_miss_urls(
                conn, "ror_api_cache",
                miss_ttl_days=miss_ttl_days,
                drop_legacy_misses=drop_legacy_misses,
                ref_now=ref_now,
            )
            if u not in superseded_set
        ]

        if not dry_run:
            conn.execute("BEGIN")
            try:
                if superseded_ror:
                    _delete_urls(conn, "ror_api_cache", superseded_ror)
                if expired_api:
                    _delete_urls(conn, "api_cache", expired_api)
                if expired_ror:
                    _delete_urls(conn, "ror_api_cache", expired_ror)
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise

            db_conn.analyze_and_optimize(conn)
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            if vacuum:
                conn.execute("VACUUM")
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        conn.close()

    bytes_after = _db_total_bytes(cache_path)
    return {
        "superseded_ror_profiles": len(superseded_ror),
        "expired_api_misses": len(expired_api),
        "expired_ror_misses": len(expired_ror),
        "bytes_before": bytes_before,
        "bytes_after": bytes_after,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="Maintain and prune api_cache.db.")
    ap.add_argument("--prune", action="store_true", help="Prune superseded ROR rows and expired misses (default)")
    ap.add_argument("--dry-run", action="store_true", help="Report what would be pruned without modifying api_cache.db")
    ap.add_argument(
        "--miss-ttl-days",
        type=int,
        default=DEFAULT_MISS_TTL_DAYS,
        help=f"Expire NULL negative misses older than this many days (default: {DEFAULT_MISS_TTL_DAYS})",
    )
    ap.add_argument(
        "--drop-legacy-misses",
        action="store_true",
        help="Also remove legacy NULL misses that predate fetched_at timestamps",
    )
    ap.add_argument("--no-vacuum", action="store_true", help="Skip VACUUM after pruning")
    args = ap.parse_args()

    stats = prune_cache(
        miss_ttl_days=max(0, args.miss_ttl_days),
        drop_legacy_misses=args.drop_legacy_misses,
        vacuum=not args.no_vacuum,
        dry_run=args.dry_run,
    )
    verb = "Would remove" if args.dry_run else "Removed"
    mb_before = stats["bytes_before"] / (1024 * 1024)
    mb_after = stats["bytes_after"] / (1024 * 1024)
    reclaimed = max(0, stats["bytes_before"] - stats["bytes_after"]) / (1024 * 1024)
    print(
        f"{verb}: {stats['superseded_ror_profiles']:,} superseded ROR profile(s), "
        f"{stats['expired_api_misses']:,} expired api_cache miss(es), "
        f"{stats['expired_ror_misses']:,} expired ror_api_cache miss(es)."
    )
    if args.dry_run:
        print(f"Dry run — api_cache.db untouched ({mb_before:.2f} MiB).")
    else:
        print(f"api_cache.db: {mb_before:.2f} MiB -> {mb_after:.2f} MiB (reclaimed {reclaimed:.2f} MiB).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
