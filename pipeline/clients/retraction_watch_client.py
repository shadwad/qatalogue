"""Offline Crossref Retraction Watch bulk CSV client.

Downloads and indexes the daily Retraction Watch CSV published by Crossref
(``gitlab.com/crossref/retraction-watch-data``) into ``reference.db`` so build-time
classification flags retracted papers and expressions of concern offline in milliseconds. `make offline-data`
downloads it again once the indexed copy is older than DEFAULT_MAX_AGE_DAYS.
"""
from __future__ import annotations

import argparse
import csv
import io
import json
import logging
import sqlite3
import urllib.error
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable

from pipeline.clients.http_retry import RetriesExhausted, doubling, request
from pipeline.core.api_config import get_email
from pipeline.core.identifiers import normalize_doi
from pipeline.db import connection as db_conn

logger = logging.getLogger("RetractionWatch")

RETRACTION_WATCH_CSV_URL = (
    "https://gitlab.com/crossref/retraction-watch-data/-/raw/main/retraction_watch.csv"
)
DEFAULT_MAX_AGE_DAYS = 7

# Priority among active non-reinstatement notices for the same DOI.
_NATURE_PRIORITY = {
    "retraction": 3,
    "expression of concern": 2,
    "correction": 1,
    "reinstatement": 0,
}

_DATE_FORMATS = (
    "%Y-%m-%d",
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%d %H:%M",
    "%m/%d/%Y %H:%M",
    "%m/%d/%Y %H:%M:%S",
    "%m/%d/%Y",
)


def init_retraction_watch_cache(conn: sqlite3.Connection) -> None:
    """Create the Retraction Watch tables on `conn`, a reference.db connection."""
    db_conn.ensure_retraction_watch_tables(conn)


def _nature_rank(nature: str) -> int:
    return _NATURE_PRIORITY.get(nature.strip().lower(), 1)


def _parse_notice_date(raw: str | None) -> tuple[int, datetime]:
    """Parse Retraction Watch dates into a sortable key ``(has_date, utc_datetime)``."""
    text = (raw or "").strip()
    if not text:
        return (0, datetime.min.replace(tzinfo=timezone.utc))
    iso_cand = text[:-1] + "+00:00" if text.endswith("Z") else text
    try:
        dt = datetime.fromisoformat(iso_cand)
        return (1, dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc))
    except ValueError:
        pass
    for fmt in _DATE_FORMATS:
        try:
            return (1, datetime.strptime(text, fmt).replace(tzinfo=timezone.utc))
        except ValueError:
            continue
    return (0, datetime.min.replace(tzinfo=timezone.utc))


def _resolve_doi_notices(notices: list[tuple[int, str, str | None, str | None]]) -> tuple[str, str | None, str | None]:
    """Resolve multiple notices for one DOI chronologically so a later Reinstatement supersedes an earlier Retraction."""
    ordered = sorted(notices, key=lambda item: (*_parse_notice_date(item[3]), item[0]))
    current: tuple[str, str | None, str | None] | None = None
    for _idx, nature, reason, rdate in ordered:
        low = nature.strip().lower()
        if low == "reinstatement":
            current = (nature, reason, rdate)
            continue
        if current is None or current[0].strip().lower() == "reinstatement":
            current = (nature, reason, rdate)
        elif _nature_rank(nature) >= _nature_rank(current[0]):
            current = (nature, reason, rdate)
    assert current is not None
    return current


def load_retraction_watch_rows(rows: Iterable[dict], *, source: str = "csv") -> int:
    """Index Retraction Watch CSV row dicts into ``reference.db.retraction_watch``.

    Atomically replaces any prior snapshot. Returns the number of unique DOIs indexed.
    """
    grouped: dict[str, list[tuple[int, str, str | None, str | None]]] = defaultdict(list)
    for row_idx, row in enumerate(rows):
        if not isinstance(row, dict):
            continue
        doi = normalize_doi(row.get("OriginalPaperDOI") or row.get("doi"))
        if not doi or doi in ("unavailable", "none", "n/a"):
            continue
        nature = (row.get("RetractionNature") or row.get("nature") or "").strip()
        if not nature:
            continue
        reason = (row.get("Reason") or row.get("reason") or "").strip() or None
        rdate = (row.get("RetractionDate") or row.get("retraction_date") or "").strip() or None
        grouped[doi].append((row_idx, nature, reason, rdate))

    by_doi = {doi: _resolve_doi_notices(notices) for doi, notices in grouped.items()}

    loaded_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    meta = {
        "source": source,
        "count": str(len(by_doi)),
        "loaded_at": loaded_at,
    }
    with db_conn.open_reference() as conn:
        init_retraction_watch_cache(conn)
        conn.execute("DELETE FROM retraction_watch")
        conn.executemany(
            "INSERT OR REPLACE INTO retraction_watch (doi, nature, reason, retraction_date) VALUES (?, ?, ?, ?)",
            [(doi, nat, reason, rdate) for doi, (nat, reason, rdate) in sorted(by_doi.items())],
        )
        conn.executemany(
            "INSERT OR REPLACE INTO retraction_watch_meta (key, value) VALUES (?, ?)",
            meta.items(),
        )
    logger.info(f"Indexed {len(by_doi):,} Retraction Watch DOIs from {source}")
    return len(by_doi)


def import_retraction_watch_csv(path: str | Path) -> int:
    """Load a local Retraction Watch CSV file into ``reference.db``."""
    csv_path = Path(path)
    if not csv_path.exists():
        raise FileNotFoundError(f"Retraction Watch CSV not found: {csv_path}")
    with csv_path.open("r", encoding="utf-8-sig", newline="") as handle:
        return load_retraction_watch_rows(csv.DictReader(handle), source=csv_path.name)


def _loaded_at(info: dict[str, str]) -> datetime | None:
    raw = (info.get("loaded_at") or "").strip()
    try:
        dt = datetime.fromisoformat(raw[:-1] + "+00:00" if raw.endswith("Z") else raw) if raw else None
    except ValueError:
        return None
    return dt if dt is None or dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def download_retraction_watch(url: str = RETRACTION_WATCH_CSV_URL, *, max_age_days: float | None = None) -> int | None:
    """Download the latest Crossref Retraction Watch CSV and index it into ``reference.db``. With ``max_age_days``, an
    indexed copy younger than that is kept (returns None), and a failed download keeps an indexed copy too."""
    info = retraction_watch_info()
    loaded = _loaded_at(info)
    if max_age_days is not None and loaded and has_retraction_watch():
        age = datetime.now(timezone.utc) - loaded
        if age < timedelta(days=max_age_days):
            logger.info(f"Retraction Watch index is {age.days} day(s) old ({int(info.get('count') or 0):,} DOIs); "
                        f"kept (refreshed after {max_age_days:g} days)")
            return None
    headers = {"User-Agent": f"Qatalogue (mailto:{get_email()})"}
    logger.info(f"Downloading Crossref Retraction Watch CSV from {url}...")
    try:
        raw = request(
            url,
            headers=headers,
            timeout=120,
            attempts=4,
            backoff=doubling(start=2),
            read=lambda resp: resp.read(),
        )
    except (urllib.error.HTTPError, RetriesExhausted) as error:
        if max_age_days is None or not has_retraction_watch():
            raise
        logger.warning(f"Could not download Retraction Watch ({error}); keeping the copy indexed {info.get('loaded_at')}")
        return None
    text = raw.decode("utf-8-sig", errors="replace")
    return load_retraction_watch_rows(csv.DictReader(io.StringIO(text)), source=url)


def has_retraction_watch() -> bool:
    """True when ``retraction_watch`` in ``reference.db`` holds indexed entries."""
    try:
        with db_conn.open_reference() as conn:
            if "retraction_watch" not in db_conn.reference_tables(conn):
                return False
            return conn.execute("SELECT 1 FROM retraction_watch LIMIT 1").fetchone() is not None
    except sqlite3.OperationalError:
        return False


def retraction_watch_info() -> dict[str, str]:
    """Return metadata for the currently indexed Retraction Watch snapshot."""
    try:
        with db_conn.open_reference() as conn:
            if "retraction_watch_meta" not in db_conn.reference_tables(conn):
                return {}
            return dict(conn.execute("SELECT key, value FROM retraction_watch_meta").fetchall())
    except sqlite3.OperationalError:
        return {}


def lookup_retractions(dois: Iterable[str] | None = None) -> dict[str, dict]:
    """Look up normalized DOIs in the local Retraction Watch index (empty dict if unavailable)."""
    wanted = sorted({d for raw in dois if (d := normalize_doi(raw))}) if dois is not None else None
    out: dict[str, dict] = {}
    try:
        with db_conn.open_reference() as conn:
            if "retraction_watch" not in db_conn.reference_tables(conn):
                return {}
            if wanted is None:
                rows = conn.execute("SELECT doi, nature, reason, retraction_date FROM retraction_watch").fetchall()
            elif wanted:
                rows = []
                for i in range(0, len(wanted), 500):
                    chunk = wanted[i:i + 500]
                    marks = ",".join("?" * len(chunk))
                    rows.extend(conn.execute(
                        f"SELECT doi, nature, reason, retraction_date FROM retraction_watch WHERE doi IN ({marks})",
                        chunk,
                    ).fetchall())
            else:
                rows = []
    except sqlite3.OperationalError:
        return {}
    for doi, nature, reason, rdate in rows:
        out[doi] = {"nature": nature, "reason": reason, "retraction_date": rdate}
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description="Manage the offline Crossref Retraction Watch index in reference.db.")
    group = ap.add_mutually_exclusive_group(required=True)
    group.add_argument("--download", action="store_true",
                       help=f"Download and index the latest Crossref Retraction Watch CSV once the indexed one is "
                            f"--max-age-days old (default {DEFAULT_MAX_AGE_DAYS})")
    group.add_argument("--file", type=Path, help="Import a local Retraction Watch CSV file")
    group.add_argument("--status", action="store_true", help="Show the currently indexed snapshot status")
    ap.add_argument("--max-age-days", type=float, default=DEFAULT_MAX_AGE_DAYS)
    ap.add_argument("--force", action="store_true", help="With --download: download whatever the indexed copy's age")
    args = ap.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(message)s")
    if args.status:
        info = retraction_watch_info()
        print(json.dumps(info, indent=2, sort_keys=True) if info else "No Retraction Watch snapshot indexed in reference.db.")
        return 0
    if args.file:
        n = import_retraction_watch_csv(args.file)
        print(f"Indexed {n:,} Retraction Watch DOIs from {args.file}")
        return 0
    n = download_retraction_watch(max_age_days=None if args.force else args.max_age_days)
    if n is not None:
        print(f"Indexed {n:,} Retraction Watch DOIs")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
