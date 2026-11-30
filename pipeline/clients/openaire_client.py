"""Cached OpenAIRE Graph API client (CC-BY 4.0 / CC0 — build-time PID discovery only).

Used strictly during build-time enrichment to cross-link missing canonical publisher DOIs
and arXiv identifiers for gap papers; resolved identifiers are then fetched from CC0 sources
(OpenAlex, Crossref, arXiv) so served records remain strictly CC0 upstream.
"""
from __future__ import annotations

import logging
import urllib.parse

from pipeline.clients.cached_json_client import CachedJsonClient, FetchResult
from pipeline.core.identifiers import (
    REPO_PREFIXES as _REPO_PREFIXES,
    clean_arxiv_id,
    normalize_doi,
)

logger = logging.getLogger("OpenAIRE")

OPENAIRE_PRODUCTS_URL = "https://api.openaire.eu/graph/v1/researchProducts"


class OpenAireClient(CachedJsonClient):
    def __init__(self, email: str | None = None, *, pause: float = 0.2):
        super().__init__(email=email, pause=pause, timeout=30, attempts=4, logger_name="OpenAIRE")

    def fetch_by_doi_result(self, doi: str, *, bypass_cache: bool = False) -> FetchResult:
        """Fetch one OpenAIRE Graph research product matching ``doi`` as a typed ``FetchResult``."""
        norm = normalize_doi(doi)
        if not norm:
            return FetchResult("not_found", None)
        query = urllib.parse.urlencode({"pid": norm, "pageSize": 1})
        url = f"{OPENAIRE_PRODUCTS_URL}?{query}"

        def _extract_first(payload):
            results = (payload or {}).get("results") or []
            return results[0] if isinstance(results, list) and results else None

        return self.fetch_json_result(url, bypass_cache=bypass_cache, label=norm, extract=_extract_first)

    def fetch_by_doi(self, doi: str, *, bypass_cache: bool = False) -> dict | None:
        """Fetch one OpenAIRE Graph research product matching ``doi`` (cached in ``api_cache.db``)."""
        return self.fetch_by_doi_result(doi, bypass_cache=bypass_cache).data


def _iter_pids(record: dict | None):
    if not isinstance(record, dict):
        return
    for entry in record.get("pids") or []:
        if isinstance(entry, dict):
            yield entry
    for inst in record.get("instances") or []:
        if isinstance(inst, dict):
            for entry in inst.get("pids") or []:
                if isinstance(entry, dict):
                    yield entry


def extract_pids(record: dict | None) -> dict[str, list[str]]:
    """Extract normalized DOIs and arXiv IDs from an OpenAIRE Graph research product record."""
    dois: list[str] = []
    arxiv_ids: list[str] = []
    for entry in _iter_pids(record):
        scheme = str(entry.get("scheme") or "").strip().lower()
        value = str(entry.get("value") or "").strip()
        if not value:
            continue
        if scheme == "doi":
            d = normalize_doi(value)
            if d and d not in dois:
                dois.append(d)
            if d and d.startswith("10.48550/arxiv."):
                aid = clean_arxiv_id(d)
                if aid and aid not in arxiv_ids:
                    arxiv_ids.append(aid)
        elif scheme == "arxiv" or "arxiv" in value.lower():
            aid = clean_arxiv_id(value)
            if aid and aid not in arxiv_ids:
                arxiv_ids.append(aid)
    return {"dois": dois, "arxiv_ids": arxiv_ids}


def extract_canonical_doi(
    record: dict | None,
    *,
    expected_prefix: str | None = None,
    exclude_doi: str | None = None,
) -> str | None:
    """Return a non-repository canonical publisher DOI linked on the OpenAIRE product."""
    excl = normalize_doi(exclude_doi)
    exp = (expected_prefix or "").strip().lower().rstrip("/")
    candidates: list[tuple[int, str]] = []
    for doi in extract_pids(record)["dois"]:
        if doi == excl:
            continue
        pfx = doi.split("/", 1)[0]
        if pfx in _REPO_PREFIXES:
            continue
        candidates.append((0 if (exp and pfx == exp) else 1, doi))
    if not candidates:
        return None
    candidates.sort()
    return candidates[0][1]


def extract_arxiv_id(record: dict | None) -> str | None:
    ids = extract_pids(record)["arxiv_ids"]
    return ids[0] if ids else None
