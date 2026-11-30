"""Cached ORCID Public API client (CC0 1.0 public researcher profiles).

Used strictly for targeted gap-filling:
  1. Resolving 'Anonymous' author rows that carry a real ORCID to their real name.
  2. Retrieving Latin credit/other names for Cyrillic/CJK author records.
  3. Checking /works DOI overlap when two distinct ORCIDs are candidates for one researcher.
"""
from __future__ import annotations

import json
import logging

from pipeline.clients import cache_store
from pipeline.clients.cached_json_client import CachedJsonClient, FetchResult
from pipeline.clients.ror_client import bare_ror_id
from pipeline.core.identifiers import (
    clean_arxiv_id as _clean_arxiv_id,
    is_latin_name,
    normalize_doi,
    normalize_orcid,
)

logger = logging.getLogger("ORCID")

ORCID_API_BASE = "https://pub.orcid.org/v3.0"


class OrcidClient(CachedJsonClient):
    def __init__(self, email: str | None = None, *, pause: float = 0.12):
        super().__init__(email=email, pause=pause, timeout=30, attempts=4, logger_name="ORCID")

    def _get_result(self, url: str, *, bypass_cache: bool = False) -> FetchResult:
        return self.fetch_json_result(url, bypass_cache=bypass_cache, not_found_statuses=(404, 409))

    def _get(self, url: str, *, bypass_cache: bool = False) -> dict | None:
        return self._get_result(url, bypass_cache=bypass_cache).data

    def fetch_record_result(self, orcid: str, *, bypass_cache: bool = False) -> FetchResult:
        """Fetch and cache the full CC0 ORCID ``/v3.0/{orcid}/record`` payload as a typed ``FetchResult``."""
        oid = normalize_orcid(orcid)
        if not oid:
            return FetchResult("not_found", None)
        return self._get_result(f"{ORCID_API_BASE}/{oid}/record", bypass_cache=bypass_cache)

    def fetch_record(self, orcid: str, *, bypass_cache: bool = False) -> dict | None:
        """Fetch and cache the full CC0 ORCID ``/v3.0/{orcid}/record`` payload (person + works + employments)."""
        return self.fetch_record_result(orcid, bypass_cache=bypass_cache).data

    def fetch_person(self, orcid: str, *, bypass_cache: bool = False) -> dict | None:
        oid = normalize_orcid(orcid)
        if not oid:
            return None
        if not bypass_cache:
            hit, rec = cache_store.get_cached(f"{ORCID_API_BASE}/{oid}/record")
            if hit:
                return rec.get("person") if isinstance(rec, dict) else None
        return self._get(f"{ORCID_API_BASE}/{oid}/person", bypass_cache=bypass_cache)

    def fetch_works(self, orcid: str, *, bypass_cache: bool = False) -> dict | None:
        oid = normalize_orcid(orcid)
        if not oid:
            return None
        if not bypass_cache:
            hit, rec = cache_store.get_cached(f"{ORCID_API_BASE}/{oid}/record")
            if hit:
                return (rec.get("activities-summary") or {}).get("works") if isinstance(rec, dict) else None
        return self._get(f"{ORCID_API_BASE}/{oid}/works", bypass_cache=bypass_cache)


def get_cached_record(orcid: str) -> dict | None:
    """Return a cached ORCID ``/record`` dict from ``api_cache.db`` (zero HTTP)."""
    oid = normalize_orcid(orcid)
    if not oid:
        return None
    hit, rec = cache_store.get_cached(f"{ORCID_API_BASE}/{oid}/record")
    return rec if (hit and isinstance(rec, dict)) else None


def get_cached_person(orcid: str) -> dict | None:
    """Return a cached ORCID ``/person`` dict (checking ``/record`` first, then legacy ``/person``; zero HTTP)."""
    oid = normalize_orcid(orcid)
    if not oid:
        return None
    rec = get_cached_record(oid)
    if rec is not None:
        person = rec.get("person")
        if isinstance(person, dict):
            return person
    hit, person = cache_store.get_cached(f"{ORCID_API_BASE}/{oid}/person")
    return person if (hit and isinstance(person, dict)) else None


def get_cached_works(orcid: str) -> dict | None:
    """Return a cached ORCID ``/works`` dict (checking ``/record`` first, then legacy ``/works``; zero HTTP)."""
    oid = normalize_orcid(orcid)
    if not oid:
        return None
    rec = get_cached_record(oid)
    if rec is not None:
        works = (rec.get("activities-summary") or {}).get("works")
        if isinstance(works, dict):
            return works
    hit, works = cache_store.get_cached(f"{ORCID_API_BASE}/{oid}/works")
    return works if (hit and isinstance(works, dict)) else None


def load_cached_orcid_payloads() -> dict[str, dict[str, dict]]:
    """Batch-load all cached ORCID ``/record``, ``/person``, and ``/works`` payloads from ``api_cache.db`` (zero HTTP).

    Returns ``{'records': {orcid: dict}, 'persons': {orcid: dict}, 'works': {orcid: dict}}`` in a
    single SQLite scan so disambiguation stages avoid issuing per-ORCID queries across tens of
    thousands of staging authors.
    """
    import sqlite3
    from pipeline.db import connection as db_conn

    records: dict[str, dict] = {}
    persons: dict[str, dict] = {}
    works: dict[str, dict] = {}
    prefix = f"{ORCID_API_BASE}/"
    try:
        with db_conn.open_cache() as conn:
            has_tbl = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='api_cache'"
            ).fetchone()
            if not has_tbl:
                return {"records": records, "persons": persons, "works": works}
            for url, raw in conn.execute(
                "SELECT url, response FROM api_cache WHERE url LIKE ? AND response IS NOT NULL",
                (f"{prefix}%",),
            ):
                if not isinstance(url, str) or not url.startswith(prefix):
                    continue
                tail = url[len(prefix):]
                parts = tail.split("/", 1)
                if len(parts) != 2:
                    continue
                oid = normalize_orcid(parts[0])
                kind = parts[1].strip().lower()
                if not oid or kind not in ("record", "person", "works"):
                    continue
                try:
                    data = json.loads(raw)
                except (TypeError, json.JSONDecodeError):
                    continue
                if not isinstance(data, dict):
                    continue
                if kind == "record":
                    records[oid] = data
                elif kind == "person":
                    persons[oid] = data
                elif kind == "works":
                    works[oid] = data
    except sqlite3.OperationalError:
        pass
    # Prefer /record contents when present (filling persons & works maps transparently).
    for oid, rec in records.items():
        p = rec.get("person")
        if isinstance(p, dict):
            persons[oid] = p
        w = (rec.get("activities-summary") or {}).get("works")
        if isinstance(w, dict):
            works[oid] = w
    return {"records": records, "persons": persons, "works": works}


def _unwrap_person(payload: dict | None) -> dict | None:
    if not isinstance(payload, dict):
        return None
    if isinstance(payload.get("person"), dict):
        return payload["person"]
    return payload


def _unwrap_works(payload: dict | None) -> dict | None:
    if not isinstance(payload, dict):
        return None
    if isinstance(payload.get("activities-summary"), dict):
        works = payload["activities-summary"].get("works")
        if isinstance(works, dict):
            return works
    return payload


def extract_person_names(person: dict | None) -> dict:
    """Parse credit name, given/family name, other names, and best Latin name from an ORCID /person or /record payload."""
    empty = {"credit_name": None, "given": None, "family": None, "full_name": None, "other_names": [], "latin_name": None}
    person_obj = _unwrap_person(person)
    if not isinstance(person_obj, dict):
        return empty
    name_obj = person_obj.get("name") or {}
    credit = ((name_obj.get("credit-name") or {}).get("value") or "").strip() or None
    given = ((name_obj.get("given-names") or {}).get("value") or "").strip() or None
    family = ((name_obj.get("family-name") or {}).get("value") or "").strip() or None
    full = f"{given or ''} {family or ''}".strip() or credit
    other_names: list[str] = []
    for item in (person_obj.get("other-names") or {}).get("other-name") or []:
        val = (item.get("content") or "").strip()
        if val and val not in other_names:
            other_names.append(val)
    candidates = [c for c in [credit, full, *other_names] if c]
    latin = next((c for c in candidates if is_latin_name(c)), None)
    return {
        "credit_name": credit,
        "given": given,
        "family": family,
        "full_name": full,
        "other_names": other_names,
        "latin_name": latin,
    }


def extract_other_names(person_or_record: dict | None) -> list[str]:
    """Return deduplicated ORCID ``other-names`` from either a ``/person`` or ``/record`` payload."""
    return list(extract_person_names(person_or_record).get("other_names") or [])


def extract_work_identifiers(works_or_record: dict | None) -> dict[str, set[str]]:
    """Return ``{'dois': set[str], 'arxiv_ids': set[str]}`` from an ORCID ``/works`` or ``/record`` payload."""
    works = _unwrap_works(works_or_record)
    dois: set[str] = set()
    arxiv_ids: set[str] = set()
    if not isinstance(works, dict):
        return {"dois": dois, "arxiv_ids": arxiv_ids}
    for group in works.get("group") or []:
        if not isinstance(group, dict):
            continue
        containers = [group] + list(group.get("work-summary") or [])
        for obj in containers:
            if not isinstance(obj, dict):
                continue
            for ext in (obj.get("external-ids") or {}).get("external-id") or []:
                if not isinstance(ext, dict):
                    continue
                etype = str(ext.get("external-id-type") or "").strip().lower()
                raw_val = (ext.get("external-id-value") or "").strip()
                if not raw_val:
                    continue
                if etype == "doi":
                    val = normalize_doi(raw_val)
                    if val:
                        dois.add(val)
                        aid = _clean_arxiv_id(val)
                        if aid:
                            arxiv_ids.add(aid)
                elif etype == "arxiv":
                    aid = _clean_arxiv_id(raw_val)
                    if aid:
                        arxiv_ids.add(aid)
    return {"dois": dois, "arxiv_ids": arxiv_ids}


def extract_work_dois(works: dict | None) -> set[str]:
    """Return all normalized lowercase DOIs listed on an ORCID ``/works`` or ``/record`` payload."""
    return extract_work_identifiers(works)["dois"]


def extract_employment_rors(record: dict | None) -> set[str]:
    """Extract bare ROR IDs from ORCID ``/record`` employments (build-time disambiguation corroboration only)."""
    if not isinstance(record, dict):
        return set()
    emp = (record.get("activities-summary") or {}).get("employments") or {}
    if not isinstance(emp, dict):
        return set()
    rors: set[str] = set()
    for group in emp.get("affiliation-group") or []:
        if not isinstance(group, dict):
            continue
        for summary_wrap in group.get("summaries") or []:
            if not isinstance(summary_wrap, dict):
                continue
            summary = summary_wrap.get("employment-summary") or summary_wrap
            if not isinstance(summary, dict):
                continue
            org = summary.get("organization") or {}
            disamb = org.get("disambiguated-organization") or {}
            if str(disamb.get("disambiguation-source") or "").strip().upper() == "ROR":
                rid = bare_ror_id(str(disamb.get("disambiguated-organization-identifier") or ""))
                if rid:
                    rors.add(rid)
    return rors
