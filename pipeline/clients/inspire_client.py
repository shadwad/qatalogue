"""Cached INSPIRE-HEP Literature API client (CC0 1.0 physics metadata).

Used as a targeted fallback for physics venues (APS, Quantum) when a paper still lacks
affiliations or an arXiv link after OpenAlex + Crossref.
"""
from __future__ import annotations

import logging
import urllib.parse

from pipeline.clients.cached_json_client import CachedJsonClient, FetchResult
from pipeline.core.identifiers import clean_arxiv_id, normalize_doi, normalize_orcid

logger = logging.getLogger("INSPIRE")

INSPIRE_LIT_URL = "https://inspirehep.net/api/literature"


def _reorder_inspire_name(raw: str | None) -> str | None:
    name = (raw or "").strip()
    if not name:
        return None
    if "," in name:
        family, given = name.split(",", 1)
        return f"{given.strip()} {family.strip()}".strip()
    return name


class InspireClient(CachedJsonClient):
    def __init__(self, email: str | None = None, *, pause: float = 0.35):
        super().__init__(email=email, pause=pause, timeout=30, attempts=4, logger_name="INSPIRE")

    def fetch_by_doi_result(self, doi: str, *, bypass_cache: bool = False) -> FetchResult:
        """Fetch one INSPIRE-HEP literature record by DOI as a typed ``FetchResult``."""
        norm = normalize_doi(doi)
        if not norm:
            return FetchResult("not_found", None)
        query = urllib.parse.urlencode({"q": f'doi:"{norm}"', "size": 1})
        url = f"{INSPIRE_LIT_URL}?{query}"

        def _extract_first(payload):
            hits = ((payload or {}).get("hits") or {}).get("hits") or []
            return hits[0] if hits else None

        return self.fetch_json_result(url, bypass_cache=bypass_cache, label=norm, extract=_extract_first)

    def fetch_by_doi(self, doi: str, *, bypass_cache: bool = False) -> dict | None:
        """Fetch one INSPIRE-HEP literature record by DOI, cached in ``api_cache.db`` (None if not found)."""
        return self.fetch_by_doi_result(doi, bypass_cache=bypass_cache).data


def extract_arxiv_id(record: dict | None) -> str | None:
    meta = (record or {}).get("metadata") or {}
    for entry in meta.get("arxiv_eprints") or []:
        aid = clean_arxiv_id(entry.get("value"))
        if aid:
            return aid
    return None


def extract_abstract(record: dict | None) -> str | None:
    meta = (record or {}).get("metadata") or {}
    for entry in meta.get("abstracts") or []:
        val = (entry.get("value") or "").strip()
        if val:
            return " ".join(val.split())
    return None


def extract_authors(record: dict | None) -> list[dict]:
    """Extract normalized author dicts ``{name, given, family, orcid, affiliations}`` from an INSPIRE record."""
    meta = (record or {}).get("metadata") or {}
    out: list[dict] = []
    for raw in meta.get("authors") or []:
        if not isinstance(raw, dict):
            continue
        full = _reorder_inspire_name(raw.get("full_name"))
        family = (raw.get("last_name") or "").strip() or None
        given = (raw.get("first_name") or "").strip() or None
        orcid = None
        for ident in raw.get("ids") or []:
            if str(ident.get("schema") or "").upper() == "ORCID":
                oid = normalize_orcid(str(ident.get("value") or ""))
                if oid:
                    orcid = oid
                    break
        affs: list[str] = []
        for aff in raw.get("affiliations") or []:
            val = (aff.get("value") or "").strip()
            if val and val not in affs:
                affs.append(val)
        for raw_aff in raw.get("raw_affiliations") or []:
            val = (raw_aff.get("value") or "").strip()
            if val and val not in affs:
                affs.append(val)
        out.append({
            "name": full,
            "given": given,
            "family": family,
            "orcid": orcid,
            "affiliations": affs,
        })
    return out
