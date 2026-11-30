"""Cached Europe PMC client (build-time article-type filtering for Science / Science Advances / Nature).

Article-type labels from Europe PMC are used strictly during build-time filtering in
``pipeline/enrichment/article_types.py`` / ``classify_articles.py`` and are never redistributed in ``serve.db``.
Abstracts are never extracted or cached from Europe PMC.
"""
from __future__ import annotations

import logging
import urllib.parse

from pipeline.clients.cached_json_client import CachedJsonClient, FetchResult
from pipeline.core.identifiers import normalize_doi

logger = logging.getLogger("EuropePMC")

EUROPEPMC_SEARCH_URL = "https://www.ebi.ac.uk/europepmc/webservices/rest/search"
_GENERIC_PUBTYPES = frozenset({"journal article", "article", "english abstract", "research support, non-u.s. gov't",
                               "research support, u.s. gov't, non-p.h.s.", "research support, n.i.h., extramural"})
# Priority order when Europe PMC attaches multiple pubType labels to one record.
_SPECIFIC_PRIORITY = (
    "retraction of publication", "retracted publication", "published erratum", "erratum", "correction",
    "expression of concern", "editorial", "news", "comment", "letter", "review", "review-article",
    "systematic review", "perspective", "tutorial", "research-article",
)


class EuropePmcClient(CachedJsonClient):
    def __init__(self, email: str | None = None, *, pause: float = 0.15):
        super().__init__(email=email, pause=pause, timeout=30, attempts=4, logger_name="EuropePMC")

    def fetch_by_doi_result(self, doi: str, *, bypass_cache: bool = False) -> FetchResult:
        """Return typed ``FetchResult`` for Europe PMC core metadata matching ``doi``."""
        norm = normalize_doi(doi)
        if not norm:
            return FetchResult("not_found", None)
        query = urllib.parse.urlencode({"query": f'DOI:"{norm}"', "resultType": "core", "format": "json"})
        url = f"{EUROPEPMC_SEARCH_URL}?{query}"

        def _extract_match(payload):
            results = ((payload or {}).get("resultList") or {}).get("result") or []
            match = next((r for r in results if isinstance(r, dict) and normalize_doi(r.get("doi")) == norm), None)
            if not match:
                return None
            return {"doi": match.get("doi"), "pubTypeList": match.get("pubTypeList")}

        return self.fetch_json_result(url, bypass_cache=bypass_cache, label=norm, extract=_extract_match)

    def fetch_by_doi(self, doi: str, *, bypass_cache: bool = False) -> dict | None:
        """Return the Europe PMC core metadata record matching ``doi``, cached in ``api_cache.db``."""
        return self.fetch_by_doi_result(doi, bypass_cache=bypass_cache).data


def extract_article_type(record: dict | None) -> tuple[str | None, str | None]:
    """Pick the most informative publication type and joined detail label from a Europe PMC record."""
    if not isinstance(record, dict):
        return None, None
    raw_types = (record.get("pubTypeList") or {}).get("pubType") or []
    if isinstance(raw_types, str):
        raw_types = [raw_types]
    types = [t.strip() for t in raw_types if isinstance(t, str) and t.strip()]
    if not types:
        return None, None
    by_lower = {t.lower(): t for t in types}
    for wanted in _SPECIFIC_PRIORITY:
        if wanted in by_lower:
            return by_lower[wanted], " ; ".join(types)
    specific = [t for t in types if t.lower() not in _GENERIC_PUBTYPES]
    chosen = specific[0] if specific else types[0]
    return chosen, " ; ".join(types)
