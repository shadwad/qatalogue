"""Cached DataCite REST API client (CC0 1.0 DOI metadata).

Used strictly for off-prefix repository DOIs (e.g., RWTH 10.18154/*, FZJ 10.34734/*,
Zenodo 10.5281/*, GSI 10.15120/*, DESY 10.3204/*, OSTI 10.2172/*) to resolve
``relatedIdentifiers`` directly to their canonical publisher DOI and/or arXiv ID.
"""
from __future__ import annotations

import logging
import urllib.parse

from pipeline.clients.cached_json_client import CachedJsonClient, FetchResult
from pipeline.core.identifiers import (
    REPO_PREFIXES as _REPO_PREFIXES,
    clean_arxiv_id,
    is_repository_doi,
    normalize_doi,
)

__all__ = [
    "DATACITE_DOIS_URL",
    "DataCiteClient",
    "extract_arxiv_id",
    "extract_canonical_doi",
    "is_repository_doi",
]

logger = logging.getLogger("DataCite")

DATACITE_DOIS_URL = "https://api.datacite.org/dois"

# Relation types that link a repository deposit to its canonical published article.
_CANONICAL_RELATIONS = (
    "isvariantformof",
    "isidenticalto",
    "ispublishedin",
    "isversionof",
    "ispreviousversionof",
    "isnewversionof",
    "isderivedfrom",
)


class DataCiteClient(CachedJsonClient):
    def __init__(self, email: str | None = None, *, pause: float = 0.1):
        super().__init__(email=email, pause=pause, timeout=30, attempts=4, logger_name="DataCite")

    def fetch_doi_result(self, doi: str, *, bypass_cache: bool = False) -> FetchResult:
        """Fetch DataCite JSON metadata for ``doi`` as a typed ``FetchResult``."""
        norm = normalize_doi(doi)
        if not norm:
            return FetchResult("not_found", None)
        url = f"{DATACITE_DOIS_URL}/{urllib.parse.quote(norm, safe='')}"
        return self.fetch_json_result(url, bypass_cache=bypass_cache, label=norm)

    def fetch_doi(self, doi: str, *, bypass_cache: bool = False) -> dict | None:
        """Fetch DataCite JSON metadata for ``doi``, cached in ``api_cache.db`` (None on 404/error)."""
        return self.fetch_doi_result(doi, bypass_cache=bypass_cache).data


def _related_identifiers(record: dict | None) -> list[dict]:
    if not isinstance(record, dict):
        return []
    attrs = (record.get("data") or {}).get("attributes") if isinstance(record.get("data"), dict) else record.get("attributes")
    if not isinstance(attrs, dict):
        return []
    rels = attrs.get("relatedIdentifiers") or []
    return [r for r in rels if isinstance(r, dict)]


def extract_canonical_doi(
    record: dict | None,
    *,
    expected_prefix: str | None = None,
    exclude_doi: str | None = None,
) -> str | None:
    """Return the best canonical publisher DOI referenced by ``relatedIdentifiers``."""
    excl = normalize_doi(exclude_doi)
    exp = (expected_prefix or "").strip().lower().rstrip("/")
    candidates: list[tuple[int, int, str]] = []
    for rel in _related_identifiers(record):
        id_type = str(rel.get("relatedIdentifierType") or "").strip().lower()
        rel_type = str(rel.get("relationType") or "").strip().lower()
        if id_type != "doi" or rel_type not in _CANONICAL_RELATIONS:
            continue
        target = normalize_doi(rel.get("relatedIdentifier"))
        if not target or target == excl:
            continue
        pfx = target.split("/", 1)[0]
        if pfx in _REPO_PREFIXES:
            continue
        matches_expected = 0 if (exp and pfx == exp) else 1
        rel_rank = _CANONICAL_RELATIONS.index(rel_type)
        candidates.append((matches_expected, rel_rank, target))
    if not candidates:
        return None
    candidates.sort()
    return candidates[0][2]


def extract_arxiv_id(record: dict | None) -> str | None:
    """Return an arXiv ID from ``relatedIdentifiers`` (e.g. arXiv type or 10.48550/arXiv.* DOI)."""
    for rel in _related_identifiers(record):
        id_type = str(rel.get("relatedIdentifierType") or "").strip().lower()
        val = str(rel.get("relatedIdentifier") or "").strip()
        if not val:
            continue
        if id_type == "arxiv" or "arxiv" in val.lower() or "10.48550/arxiv." in val.lower():
            aid = clean_arxiv_id(val)
            if aid:
                return aid
    return None
