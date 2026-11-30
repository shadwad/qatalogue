"""Cached NCBI PubMed E-utilities client (NLM bibliographic metadata; US Public Domain — strictly build-time only).

Complements Springer Nature and Europe PMC for Nature / Science / Science Advances records
missing a publisher article type. Batches up to 200 PMIDs per ``efetch`` call (skipping
``esearch`` whenever OpenAlex already supplied ``papers.pmid``) and respects NCBI rate limits
(3 req/s without key, 10 req/s when optional ``NCBI_API_KEY`` is set).

Strict license boundary: extracts ONLY build-time article types and correction/retraction flags
(``<CommentsCorrectionsList>``). Never extracts or caches PubMed abstracts, author names, or affiliations.
"""
from __future__ import annotations

import logging
import re
import urllib.error
import urllib.parse
import xml.etree.ElementTree as ET

from pipeline.clients import cache_store
from pipeline.clients.http_retry import RetriesExhausted, doubling, request
from pipeline.core.api_config import get_email, get_setting
from pipeline.core.identifiers import normalize_doi

logger = logging.getLogger("PubMed")

NCBI_EUTILS_BASE = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils"
PUBMED_SEARCH_BATCH = 20
PUBMED_FETCH_BATCH = 200

_PMID_RE = re.compile(r"(\d+)$")
_CORRECTION_REF_TYPES = frozenset({
    "RetractionIn",
    "RetractionOf",
    "ErratumIn",
    "ErratumFor",
    "CommentIn",
    "ExpressionOfConcernIn",
})
_GENERIC_PUBTYPES = frozenset({
    "journal article", "article", "english abstract", "research support, non-u.s. gov't",
    "research support, u.s. gov't, non-p.h.s.", "research support, n.i.h., extramural",
    "research support, u.s. gov't, p.h.s.",
})
_SPECIFIC_PRIORITY = (
    "retraction of publication", "retracted publication", "published erratum", "erratum", "correction",
    "expression of concern", "editorial", "news", "comment", "letter", "review", "systematic review",
    "biography", "portrait", "interview", "introductory journal article", "journal article",
)


def normalize_pmid(raw: str | None) -> str | None:
    text = str(raw or "").strip().rstrip("/")
    m = _PMID_RE.search(text)
    return m.group(1) if m else None


def parse_esearch_pmids(xml_bytes: bytes) -> list[str]:
    root = ET.fromstring(xml_bytes)
    return [el.text.strip() for el in root.findall(".//IdList/Id") if el.text and el.text.strip()]


def parse_efetch_records(xml_bytes: bytes) -> list[dict]:
    """Parse PubMed ``efetch`` XML into build-time-only record dicts.

    Each dict contains ``pmid``, ``doi``, ``pub_types``, and ``comments_corrections``.
    Abstract, author, and affiliation elements are intentionally ignored.
    """
    out: list[dict] = []
    root = ET.fromstring(xml_bytes)
    for article in root.findall(".//PubmedArticle"):
        pmid = normalize_pmid(article.findtext(".//MedlineCitation/PMID"))
        doi = None
        for aid in article.findall(".//ArticleIdList/ArticleId"):
            id_type = (aid.get("IdType") or "").lower()
            if id_type == "doi" and aid.text and not doi:
                doi = normalize_doi(aid.text) or None
            elif id_type == "pubmed" and aid.text and not pmid:
                pmid = normalize_pmid(aid.text)
        if not doi:
            for eloc in article.findall(".//ELocationID"):
                if (eloc.get("EIdType") or "").lower() == "doi" and eloc.text:
                    doi = normalize_doi(eloc.text) or None
                    if doi:
                        break
        if not pmid and not doi:
            continue
        pub_types = [
            pt.text.strip()
            for pt in article.findall(".//PublicationTypeList/PublicationType")
            if pt.text and pt.text.strip()
        ]
        cc_map: dict[str, list[str]] = {}
        for cc in article.findall(".//CommentsCorrectionsList/CommentsCorrections"):
            rtype = (cc.get("RefType") or "").strip()
            if rtype not in _CORRECTION_REF_TYPES:
                continue
            ref_pmid = normalize_pmid(cc.findtext("PMID"))
            ref_source = (cc.findtext("RefSource") or "").strip()
            val = ref_pmid or ref_source or "1"
            cc_map.setdefault(rtype, []).append(val)
        out.append({
            "pmid": pmid,
            "doi": doi,
            "pub_types": pub_types,
            "comments_corrections": cc_map,
        })
    return out


def parse_efetch_pubtypes(xml_bytes: bytes) -> dict[str, list[str]]:
    """Parse PubMed ``efetch`` XML into ``{normalized_doi: [PublicationType, ...]}``."""
    out: dict[str, list[str]] = {}
    for rec in parse_efetch_records(xml_bytes):
        if rec["doi"] and rec["pub_types"]:
            out[rec["doi"]] = rec["pub_types"]
    return out


def extract_article_type(pub_types_or_rec: list[str] | dict | None) -> tuple[str | None, str | None]:
    """Pick the most informative publication type and joined detail label from PubMed types or record."""
    if isinstance(pub_types_or_rec, dict):
        pub_types = pub_types_or_rec.get("pub_types")
    else:
        pub_types = pub_types_or_rec
    if not pub_types:
        return None, None
    types = [t.strip() for t in pub_types if isinstance(t, str) and t.strip()]
    if not types:
        return None, None
    by_lower = {t.lower(): t for t in types}
    for wanted in _SPECIFIC_PRIORITY:
        if wanted in by_lower:
            return by_lower[wanted], " ; ".join(types)
    specific = [t for t in types if t.lower() not in _GENERIC_PUBTYPES]
    chosen = specific[0] if specific else types[0]
    return chosen, " ; ".join(types)


def extract_correction_flags(record: dict | None) -> dict[str, bool]:
    """Extract build-time retraction / erratum / comment / expression-of-concern booleans from a PubMed record."""
    if not isinstance(record, dict):
        return {"retracted": False, "erratum": False, "comment": False, "expression_of_concern": False}
    cc = record.get("comments_corrections") or {}
    return {
        "retracted": bool(cc.get("RetractionIn") or cc.get("RetractionOf")),
        "erratum": bool(cc.get("ErratumIn") or cc.get("ErratumFor")),
        "comment": bool(cc.get("CommentIn")),
        "expression_of_concern": bool(cc.get("ExpressionOfConcernIn")),
    }


class PubMedClient:
    def __init__(self, email: str | None = None, *, api_key: str | None = None, pause: float | None = None):
        self.email = email or get_email()
        self.api_key = (api_key if api_key is not None else get_setting("NCBI_API_KEY")).strip()
        self.headers = {"User-Agent": f"Qatalogue (mailto:{self.email})"}
        self.pause = pause if pause is not None else (0.12 if self.api_key else 0.36)

    def _cache_key(self, doi: str) -> str:
        return f"pubmed:doi:{normalize_doi(doi)}"

    def _pmid_cache_key(self, pmid: str) -> str:
        return f"pubmed:pmid:{normalize_pmid(pmid)}"

    def _eutils_params(self, extra: dict, *, include_key: bool = True) -> dict:
        params = dict(extra)
        params["tool"] = "Qatalogue"
        params["email"] = self.email
        if include_key and self.api_key:
            params["api_key"] = self.api_key
        return params

    def _eutils_urls(self, endpoint: str, extra: dict) -> tuple[str, str]:
        """Return ``(actual_url, shown_url)`` where ``shown_url`` omits ``api_key`` from logs."""
        actual = f"{NCBI_EUTILS_BASE}/{endpoint}?" + urllib.parse.urlencode(self._eutils_params(extra, include_key=True))
        shown = f"{NCBI_EUTILS_BASE}/{endpoint}?" + urllib.parse.urlencode(self._eutils_params(extra, include_key=False))
        return actual, shown

    def _efetch_pmids(self, pmids: list[str]) -> tuple[list[dict], set[str]]:
        """Fetch PMID batches and return ``(records, failed_pmids)`` so transient failures are never negative-cached."""
        found: list[dict] = []
        failed: set[str] = set()
        for j in range(0, len(pmids), PUBMED_FETCH_BATCH):
            id_chunk = pmids[j:j + PUBMED_FETCH_BATCH]
            fetch_url, shown_url = self._eutils_urls(
                "efetch.fcgi",
                {"db": "pubmed", "id": ",".join(id_chunk), "retmode": "xml"},
            )
            try:
                batch_recs = request(
                    fetch_url,
                    headers=self.headers,
                    timeout=45,
                    attempts=4,
                    pause=self.pause,
                    backoff=doubling(start=2),
                    parse=parse_efetch_records,
                    parse_errors=(ET.ParseError, ValueError),
                    shown=shown_url,
                )
                found.extend(batch_recs)
            except (urllib.error.HTTPError, RetriesExhausted) as e:
                logger.warning(f"PubMed efetch failed for {len(id_chunk)} PMIDs: {e}")
                failed.update(id_chunk)
                continue
        return found, failed

    def fetch_batch_by_pmids_result(
        self,
        pmids: list[str],
        *,
        bypass_cache: bool = False,
    ) -> tuple[dict[str, dict | None], set[str]]:
        """Directly ``efetch`` PubMed records for known PMIDs, returning ``(settled_by_pmid, failed_pmids)``."""
        norm_pmids = sorted({p for raw in pmids if (p := normalize_pmid(raw))})
        out: dict[str, dict | None] = {}
        missing: list[str] = []
        for pmid in norm_pmids:
            hit, val = cache_store.get_cached(self._pmid_cache_key(pmid), bypass=bypass_cache)
            if hit:
                out[pmid] = val if isinstance(val, dict) else None
            else:
                missing.append(pmid)
        if not missing:
            return out, set()

        recs, failed = self._efetch_pmids(missing)
        fetched = {rec["pmid"]: rec for rec in recs if rec.get("pmid")}
        for pmid in missing:
            if pmid in failed:
                continue
            rec = fetched.get(pmid)
            cache_store.set_cached(self._pmid_cache_key(pmid), rec)
            if rec and rec.get("doi"):
                cache_store.set_cached(self._cache_key(rec["doi"]), rec)
            out[pmid] = rec
        return out, failed

    def fetch_batch_by_pmids(
        self,
        pmids: list[str],
        *,
        bypass_cache: bool = False,
    ) -> dict[str, dict | None]:
        """Directly ``efetch`` PubMed build-time records for known PMIDs (skipping ``esearch``)."""
        out, _failed = self.fetch_batch_by_pmids_result(pmids, bypass_cache=bypass_cache)
        return out

    def fetch_batch_records_by_dois_result(
        self,
        dois: list[str],
        *,
        bypass_cache: bool = False,
    ) -> tuple[dict[str, dict | None], set[str]]:
        """Look up PubMed records for DOIs via ``esearch`` + ``efetch``, returning ``(settled_by_doi, failed_dois)``."""
        norm_dois = sorted({d for raw in dois if (d := normalize_doi(raw))})
        out: dict[str, dict | None] = {}
        missing: list[str] = []
        for doi in norm_dois:
            hit, val = cache_store.get_cached(self._cache_key(doi), bypass=bypass_cache)
            if hit:
                if isinstance(val, list):
                    out[doi] = {"pmid": None, "doi": doi, "pub_types": val, "comments_corrections": {}}
                elif isinstance(val, dict):
                    out[doi] = val
                else:
                    out[doi] = None
            else:
                missing.append(doi)
        if not missing:
            return out, set()

        failed_dois: set[str] = set()
        for i in range(0, len(missing), PUBMED_SEARCH_BATCH):
            chunk = missing[i:i + PUBMED_SEARCH_BATCH]
            term = " OR ".join(f'"{d.replace(chr(34), "")}"[DOI]' for d in chunk)
            search_url, shown_url = self._eutils_urls(
                "esearch.fcgi",
                {"db": "pubmed", "term": term, "retmax": len(chunk) * 2},
            )
            try:
                pmids = request(
                    search_url,
                    headers=self.headers,
                    timeout=30,
                    attempts=4,
                    pause=self.pause,
                    backoff=doubling(start=2),
                    parse=parse_esearch_pmids,
                    parse_errors=(ET.ParseError, ValueError),
                    shown=shown_url,
                )
            except (urllib.error.HTTPError, RetriesExhausted) as e:
                logger.warning(f"PubMed esearch failed for {len(chunk)} DOIs: {e}")
                failed_dois.update(chunk)
                continue

            recs, failed_pmids = self._efetch_pmids(pmids) if pmids else ([], set())
            found = {rec["doi"]: rec for rec in recs if rec.get("doi")}
            for doi in chunk:
                rec = found.get(doi)
                if rec is None and failed_pmids:
                    # An efetch chunk failed, so we cannot confirm whether this DOI is truly absent.
                    failed_dois.add(doi)
                    continue
                cache_store.set_cached(self._cache_key(doi), rec)
                if rec and rec.get("pmid"):
                    cache_store.set_cached(self._pmid_cache_key(rec["pmid"]), rec)
                out[doi] = rec
        return out, failed_dois

    def fetch_batch_records_by_dois(
        self,
        dois: list[str],
        *,
        bypass_cache: bool = False,
    ) -> dict[str, dict | None]:
        """Look up PubMed build-time records for DOIs via ``esearch`` + ``efetch`` (backward-compatible cache)."""
        out, _failed = self.fetch_batch_records_by_dois_result(dois, bypass_cache=bypass_cache)
        return out

    def fetch_batch_by_dois(
        self,
        dois: list[str],
        *,
        bypass_cache: bool = False,
    ) -> dict[str, list[str] | None]:
        """Look up PubMed publication types for a batch of DOIs, caching each DOI in ``api_cache.db``."""
        records = self.fetch_batch_records_by_dois(dois, bypass_cache=bypass_cache)
        return {
            doi: (rec["pub_types"] if isinstance(rec, dict) and rec.get("pub_types") else None)
            for doi, rec in records.items()
        }
