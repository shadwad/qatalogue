"""Offline CC0 1.0 arXiv OAI-PMH metadata harvester & local index.

Harvests arXiv sets (by default quant-ph, cond-mat and physics) via ``export.arxiv.org/oai2`` into
``reference.db.arxiv_records`` so ``enrich_papers.py`` can verify arXiv links and run reverse DOI / title lookups
offline in milliseconds (falling back to the live arXiv API for any IDs not present in the local index).
`make offline-data` harvests only what changed since the last complete harvest of the same sets.
"""
from __future__ import annotations

import argparse
import json
import logging
import re
import sqlite3
import time
import urllib.error
import urllib.parse
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from typing import Iterable

from pipeline.clients.http_retry import RetriesExhausted, doubling, request
from pipeline.core.api_config import get_email
from pipeline.core.identifiers import normalize_doi
from pipeline.core.text import title_key as norm_title
from pipeline.db import connection as db_conn

logger = logging.getLogger("arXivOAI")

ARXIV_OAI_URL = "https://export.arxiv.org/oai2"
PHYSICS_SETS = ("physics:quant-ph", "physics:cond-mat", "physics:physics")
DEFAULT_SETS = PHYSICS_SETS
OAI_DELAY = 3.1
DEFAULT_MAX_AGE_DAYS = 1.0

_NS = {
    "oai": "http://www.openarchives.org/OAI/2.0/",
    "ax": "http://arxiv.org/OAI/arXiv/",
}


def init_arxiv_cache(conn: sqlite3.Connection) -> None:
    """Create the arXiv index tables on `conn`, a reference.db connection."""
    db_conn.ensure_arxiv_tables(conn)


def parse_oai_page(xml_bytes: bytes) -> tuple[list[dict], str | None]:
    """Parse one OAI-PMH ``ListRecords`` XML page (``metadataPrefix=arXiv``) -> ``(records, resumption_token)``."""
    root = ET.fromstring(xml_bytes)
    err = root.find("oai:error", _NS)
    if err is not None:
        code = err.get("code") or ""
        if code == "noRecordsMatch":
            return [], None
        raise ValueError(f"OAI-PMH error {code}: {(err.text or '').strip()}")

    records: list[dict] = []
    for rec in root.findall(".//oai:record", _NS):
        hdr = rec.find("oai:header", _NS)
        if hdr is not None and (hdr.get("status") or "").lower() == "deleted":
            continue
        ax = rec.find(".//ax:arXiv", _NS)
        if ax is None:
            continue
        aid = re.sub(r"v\d+$", "", (ax.findtext("ax:id", "", _NS) or "").strip())
        if not aid:
            continue
        title = " ".join((ax.findtext("ax:title", "", _NS) or "").split())
        abstract = " ".join((ax.findtext("ax:abstract", "", _NS) or "").split())
        raw_cats = (ax.findtext("ax:categories", "", _NS) or "").split()
        primary = raw_cats[0] if raw_cats else None
        doi = normalize_doi(ax.findtext("ax:doi", "", _NS)) or None
        updated = (ax.findtext("ax:updated", "", _NS) or ax.findtext("ax:created", "", _NS) or "").strip() or None
        authors: list[str] = []
        author_affiliations: dict[str, list[str]] = {}
        for auth in ax.findall("ax:authors/ax:author", _NS):
            keyname = (auth.findtext("ax:keyname", "", _NS) or "").strip()
            forenames = (auth.findtext("ax:forenames", "", _NS) or "").strip()
            full = f"{forenames} {keyname}".strip() if (forenames or keyname) else ""
            if full:
                authors.append(full)
                affs = [
                    " ".join((af.text or "").split())
                    for af in auth.findall("ax:affiliation", _NS)
                    if (af.text or "").strip()
                ]
                if affs:
                    author_affiliations[full] = affs
        records.append({
            "id": aid,
            "doi": doi,
            "title": title,
            "abstract": abstract,
            "primary": primary,
            "cats": raw_cats,
            "authors": authors,
            "author_affiliations": author_affiliations,
            "updated": updated,
        })

    token_el = root.find(".//oai:resumptionToken", _NS)
    token = (token_el.text or "").strip() if token_el is not None else None
    return records, (token or None)


def save_arxiv_records(records: Iterable[dict]) -> int:
    """Upsert parsed arXiv OAI records into ``reference.db.arxiv_records``."""
    rows = []
    for rec in records:
        aid = (rec.get("id") or "").strip().lower()
        if not aid:
            continue
        aff_map = rec.get("author_affiliations") or {}
        rows.append((
            aid,
            normalize_doi(rec.get("doi")) or None,
            norm_title(rec.get("title")),
            rec.get("title") or "",
            rec.get("abstract") or "",
            rec.get("primary"),
            json.dumps(rec.get("cats") or [], ensure_ascii=False),
            json.dumps(rec.get("authors") or [], ensure_ascii=False),
            json.dumps(aff_map, ensure_ascii=False) if aff_map else None,
            rec.get("updated"),
        ))
    if not rows:
        return 0
    with db_conn.open_reference() as conn:
        init_arxiv_cache(conn)
        conn.executemany(
            """INSERT OR REPLACE INTO arxiv_records
               (arxiv_id, doi, norm_title, title, abstract, primary_cat, categories, authors, author_affiliations, updated)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            rows,
        )
    return len(rows)


def _row_to_rec(row: tuple) -> dict:
    aid, doi, _nt, title, abstract, primary, cats_json, authors_json, affs_json, updated = row
    return {
        "id": aid,
        "doi": doi,
        "title": title,
        "abstract": abstract,
        "primary": primary,
        "cats": json.loads(cats_json or "[]"),
        "authors": json.loads(authors_json or "[]"),
        "author_affiliations": json.loads(affs_json or "{}"),
        "updated": updated,
    }


def has_arxiv_dump() -> bool:
    try:
        with db_conn.open_reference() as conn:
            if "arxiv_records" not in db_conn.reference_tables(conn):
                return False
            return conn.execute("SELECT 1 FROM arxiv_records LIMIT 1").fetchone() is not None
    except sqlite3.OperationalError:
        return False


def arxiv_dump_info() -> dict[str, str]:
    try:
        with db_conn.open_reference() as conn:
            if "arxiv_dump_meta" not in db_conn.reference_tables(conn):
                return {}
            return dict(conn.execute("SELECT key, value FROM arxiv_dump_meta").fetchall())
    except sqlite3.OperationalError:
        return {}


_RECORD_COLUMNS = "arxiv_id, doi, norm_title, title, abstract, primary_cat, categories, authors, author_affiliations, updated"


def _lookup(where: str, params: list) -> list[tuple]:
    try:
        with db_conn.open_reference() as conn:
            if "arxiv_records" not in db_conn.reference_tables(conn):
                return []
            return conn.execute(f"SELECT {_RECORD_COLUMNS} FROM arxiv_records WHERE {where}", params).fetchall()
    except sqlite3.OperationalError:
        return []


def lookup_by_ids(arxiv_ids: Iterable[str]) -> dict[str, dict]:
    """Batch-fetch arXiv records from the local OAI index (lowercase bare IDs -> record dict)."""
    wanted = sorted({re.sub(r"v\d+$", "", raw.strip().lower()) for raw in arxiv_ids if raw and raw.strip()})
    out: dict[str, dict] = {}
    for i in range(0, len(wanted), 500):
        chunk = wanted[i:i + 500]
        for row in _lookup(f"arxiv_id IN ({','.join('?' * len(chunk))})", chunk):
            out[row[0]] = _row_to_rec(row)
    return out


def lookup_by_doi(doi: str | None) -> list[dict]:
    norm = normalize_doi(doi)
    return [_row_to_rec(r) for r in _lookup("doi = ?", [norm])] if norm else []


def lookup_by_norm_title(title: str | None) -> list[dict]:
    nt = norm_title(title)
    return [_row_to_rec(r) for r in _lookup("norm_title = ?", [nt])] if nt else []


def harvest_sets(
    sets: Iterable[str] = DEFAULT_SETS,
    *,
    from_date: str | None = None,
    max_pages: int | None = None,
    delay: float = OAI_DELAY,
    raise_on_error: bool = False,
) -> int:
    """Harvest OAI-PMH sets from arXiv into ``reference.db.arxiv_records`` (from ``from_date`` when given).

    Only a harvest that reaches the end of every set records the sets and the time in ``arxiv_dump_meta``, which is where
    the next update continues from; one stopped by an error or by ``max_pages`` is marked partial and moves neither."""
    headers = {"User-Agent": f"Qatalogue (mailto:{get_email()})"}
    total = 0
    set_list = list(sets)
    incomplete = False
    capped = False
    last_error: Exception | None = None
    for set_spec in set_list:
        token: str | None = None
        pages = 0
        logger.info(f"arXiv OAI-PMH: harvesting set {set_spec}" + (f" from {from_date}" if from_date else ""))
        while True:
            if max_pages is not None and pages >= max_pages:
                capped = True   # another page is waiting: the loop stops on the last one before it gets here
                break
            params = (
                {"verb": "ListRecords", "resumptionToken": token}
                if token
                else {"verb": "ListRecords", "metadataPrefix": "arXiv", "set": set_spec, **({"from": from_date} if from_date else {})}
            )
            url = f"{ARXIV_OAI_URL}?" + urllib.parse.urlencode(params)
            try:
                recs, next_token = request(
                    url,
                    headers=headers,
                    timeout=90,
                    attempts=5,
                    backoff=doubling(start=5),
                    parse=parse_oai_page,
                    parse_errors=(ET.ParseError, ValueError),
                )
            except (urllib.error.HTTPError, RetriesExhausted) as e:
                logger.warning(f"arXiv OAI-PMH stopped on {set_spec} page {pages + 1}: {e}")
                incomplete = True
                last_error = e
                break
            total += save_arxiv_records(recs)
            pages += 1
            if pages % 10 == 0:
                logger.info(f"  {set_spec}: page {pages}, {total:,} records stored")
            if not next_token:
                break
            token = next_token
            if delay:
                time.sleep(delay)

    complete = not incomplete and not capped
    with db_conn.open_reference() as conn:
        init_arxiv_cache(conn)
        count = conn.execute("SELECT COUNT(*) FROM arxiv_records").fetchone()[0]
        meta = {
            "count": str(count),
            "from_date": from_date or "",
            "status": "ok" if complete else "partial",
        }
        if complete:
            meta["sets"] = ",".join(set_list)
            meta["loaded_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        conn.executemany("INSERT OR REPLACE INTO arxiv_dump_meta (key, value) VALUES (?, ?)", meta.items())
    if incomplete:
        logger.warning(f"arXiv OAI-PMH harvest incomplete: {total:,} upserted ({count:,} total in local index)")
        if raise_on_error:
            raise RuntimeError(f"arXiv OAI-PMH harvest incomplete: {last_error}") from last_error
    elif capped:
        logger.info(f"arXiv OAI-PMH harvest stopped after {max_pages} page(s) per set: {total:,} upserted ({count:,} total "
                    "in local index); not marked complete, so the next update does not continue from it")
    else:
        logger.info(f"arXiv OAI-PMH harvest finished: {total:,} upserted ({count:,} total in local index)")
    return total


def _loaded_at(info: dict[str, str]) -> datetime | None:
    raw = (info.get("loaded_at") or "").strip()
    try:
        dt = datetime.fromisoformat(raw[:-1] + "+00:00" if raw.endswith("Z") else raw) if raw else None
    except ValueError:
        return None
    return dt if dt is None or dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def refresh_index(
    sets: Iterable[str] = DEFAULT_SETS,
    *,
    max_age_days: float | None = DEFAULT_MAX_AGE_DAYS,
    full: bool = False,
    from_date: str | None = None,
    max_pages: int | None = None,
) -> int:
    """Bring the local index of `sets` up to date: nothing when the last complete harvest of those sets is younger than
    `max_age_days`, the records changed since that harvest (from a day before it) otherwise, and everything when there
    is no complete harvest of them (or with `full`). A failed update keeps a complete earlier index and logs it; a failed
    first harvest raises. Returns how many records were stored."""
    set_list = list(sets)
    info = arxiv_dump_info()
    loaded = _loaded_at(info)
    indexed = {s for s in (info.get("sets") or "").split(",") if s}
    current = bool(loaded) and set(set_list) <= indexed
    if from_date is None and current and not full:
        age = datetime.now(timezone.utc) - loaded
        if max_age_days is not None and age < timedelta(days=max_age_days):
            logger.info(f"arXiv OAI index of {', '.join(set_list)} was harvested {loaded:%Y-%m-%d %H:%M} UTC "
                        f"({int(info.get('count') or 0):,} records); kept")
            return 0
        from_date = (loaded - timedelta(days=1)).date().isoformat()
    try:
        return harvest_sets(set_list, from_date=from_date, max_pages=max_pages, raise_on_error=True)
    except RuntimeError as error:
        if not current:
            raise
        logger.warning(f"{error}; keeping the index harvested {loaded:%Y-%m-%d}, the next run continues from there")
        return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="Manage the offline CC0 arXiv OAI-PMH index in reference.db.")
    group = ap.add_mutually_exclusive_group(required=True)
    group.add_argument("--download", action="store_true",
                       help="Harvest the sets: only what changed since the last complete harvest, when there is one")
    group.add_argument("--status", action="store_true", help="Show the currently indexed arXiv dump status")
    ap.add_argument("--sets", default=",".join(DEFAULT_SETS), help=f"Comma-separated OAI set specs (default: {','.join(DEFAULT_SETS)})")
    ap.add_argument("--full", action="store_true", help="Harvest everything, not just what changed")
    ap.add_argument("--from", dest="from_date", help="Harvest records changed since this date (YYYY-MM-DD)")
    ap.add_argument("--max-age-days", type=float, default=DEFAULT_MAX_AGE_DAYS,
                    help=f"Keep an index harvested less than this long ago (default {DEFAULT_MAX_AGE_DAYS:g})")
    ap.add_argument("--max-pages", type=int, help="Optional page cap (for testing)")
    args = ap.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(message)s")
    if args.status:
        info = arxiv_dump_info()
        print(json.dumps(info, indent=2, sort_keys=True) if info else "No arXiv OAI-PMH dump indexed in reference.db.")
        return 0
    sets = [s.strip() for s in args.sets.split(",") if s.strip()]
    try:
        n = refresh_index(sets, max_age_days=args.max_age_days, full=args.full, from_date=args.from_date,
                          max_pages=args.max_pages)
    except RuntimeError as e:
        logger.error(str(e))
        return 1
    if n:
        print(f"Harvested {n:,} arXiv records")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
