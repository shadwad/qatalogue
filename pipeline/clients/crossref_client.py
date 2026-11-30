"""Cached Crossref REST API client (CC0 factual bibliographic metadata; abstracts are build-time only).

Uses the Crossref polite pool (User-Agent with mailto) and caches responses (including 404 misses)
in ``api_cache.db`` so reruns are fast and resumable.
"""
from __future__ import annotations

import html
import logging
import re
import unicodedata
import urllib.parse

from pipeline.clients.cached_json_client import CachedJsonClient, FetchResult
from pipeline.clients.ror_client import bare_ror_id
from pipeline.core.identifiers import (
    clean_arxiv_id as _clean_arxiv_id,
    normalize_doi,
    normalize_orcid as _extract_orcid,
)

logger = logging.getLogger("Crossref")

CROSSREF_WORKS_URL = "https://api.crossref.org/works"
_TAG_RE = re.compile(r"<[^>]+>")
_LEADING_ABSTRACT_RE = re.compile(r"^\s*abstract\s*[:.\-]?\s*", re.I)
_RETRACT_TYPES = frozenset({"retraction", "withdrawal", "removed"})
_CORRECTION_TYPES = frozenset({"correction", "erratum", "corrigendum", "addendum", "clarification"})


def _ascii_tokens(text: str | None) -> list[str]:
    folded = unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode().lower()
    return re.findall(r"[a-z]+", folded)


class CrossrefClient(CachedJsonClient):
    def __init__(self, email: str | None = None, *, pause: float = 0.08):
        super().__init__(email=email, pause=pause, timeout=30, attempts=5, logger_name="Crossref")

    def fetch_work_result(self, doi: str, *, bypass_cache: bool = False) -> FetchResult:
        """Return typed ``FetchResult`` for Crossref's ``message`` object (caches hits & 404s, never errors)."""
        norm = normalize_doi(doi)
        if not norm:
            return FetchResult("not_found", None)
        url = f"{CROSSREF_WORKS_URL}/{urllib.parse.quote(norm, safe='')}"
        return self.fetch_json_result(
            url,
            bypass_cache=bypass_cache,
            label=norm,
            extract=lambda payload: (payload or {}).get("message") if isinstance(payload, dict) else None,
        )

    def fetch_work(self, doi: str, *, bypass_cache: bool = False) -> dict | None:
        """Return Crossref's ``message`` object for ``doi``, cached in ``api_cache.db`` (None on 404/error)."""
        return self.fetch_work_result(doi, bypass_cache=bypass_cache).data


def extract_reference_count(msg: dict | None) -> int | None:
    """Return Crossref's reported reference count when present."""
    if not isinstance(msg, dict):
        return None
    for key in ("reference-count", "references-count"):
        val = msg.get(key)
        if isinstance(val, int) and not isinstance(val, bool) and val >= 0:
            return val
    refs = msg.get("reference")
    if isinstance(refs, list):
        return len(refs)
    return None


def extract_abstract(msg: dict | None) -> str | None:
    """Clean JATS/XML abstract text from a Crossref message (for build-time contentless indexing only)."""
    if not msg or not msg.get("abstract"):
        return None
    text = str(msg["abstract"])
    for _ in range(3):
        unescaped = html.unescape(text)
        if unescaped == text:
            break
        text = unescaped
    text = _TAG_RE.sub(" ", text)
    text = _LEADING_ABSTRACT_RE.sub("", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text or None


def extract_is_retracted(msg: dict | None) -> bool:
    """Return True when Crossref metadata marks the work as retracted or withdrawn."""
    if not msg:
        return False
    if str(msg.get("type") or "").lower() in _RETRACT_TYPES:
        return True
    for upd in msg.get("update-to") or []:
        if str(upd.get("type") or "").lower() in _RETRACT_TYPES:
            return True
    rel = msg.get("relation") or {}
    if isinstance(rel, dict) and (rel.get("is-retracted-by") or rel.get("is-withdrawn-by")):
        return True
    return False


def extract_is_correction(msg: dict | None) -> bool:
    """Return True when Crossref ``type`` or ``update-to`` marks a correction, erratum, corrigendum, or addendum."""
    if not isinstance(msg, dict):
        return False
    if str(msg.get("type") or "").lower() in _CORRECTION_TYPES:
        return True
    for upd in msg.get("update-to") or []:
        if isinstance(upd, dict) and str(upd.get("type") or "").lower() in _CORRECTION_TYPES:
            return True
    return False


def extract_preprint_arxiv(msg: dict | None) -> str | None:
    """Extract a linked arXiv preprint ID from Crossref ``relation`` entries (``has-preprint`` / ``is-version-of``)."""
    if not isinstance(msg, dict):
        return None
    rel = msg.get("relation")
    if not isinstance(rel, dict):
        return None
    for rel_key in ("has-preprint", "is-version-of", "is-identical-to", "is-preprint-of"):
        for item in rel.get(rel_key) or []:
            if not isinstance(item, dict):
                continue
            id_type = str(item.get("id-type") or "").lower()
            raw_id = str(item.get("id") or "").strip()
            if not raw_id:
                continue
            if id_type == "arxiv" or "arxiv" in raw_id.lower():
                aid = _clean_arxiv_id(raw_id)
                if aid:
                    return aid
    return None


def extract_grants(msg: dict | None) -> list[list[str]]:
    """Extract sorted unique ``[funder, award_id]`` pairs from Crossref ``funder[].award``."""
    if not isinstance(msg, dict):
        return []
    pairs: set[tuple[str, str]] = set()
    for funder in msg.get("funder") or []:
        if not isinstance(funder, dict):
            continue
        fid = normalize_doi(funder.get("DOI")) or re.sub(r"\s+", " ", str(funder.get("name") or "")).strip()
        for award in funder.get("award") or []:
            aw = re.sub(r"\s+", " ", str(award or "")).strip()
            if aw:
                pairs.add((fid, aw))
    return [[f, a] for f, a in sorted(pairs)]


def extract_reference_dois(msg: dict | None) -> list[str]:
    """Extract deduplicated normalized cited DOIs from Crossref ``reference[].DOI``."""
    if not isinstance(msg, dict):
        return []
    seen: set[str] = set()
    out: list[str] = []
    for ref in msg.get("reference") or []:
        if not isinstance(ref, dict):
            continue
        doi = normalize_doi(ref.get("DOI"))
        if doi and doi not in seen:
            seen.add(doi)
            out.append(doi)
    return out


def extract_authors(msg: dict | None) -> list[dict]:
    """Extract normalized author dicts ``{name, given, family, orcid, affiliations, affil_rors}`` from Crossref."""
    if not msg:
        return []
    out: list[dict] = []
    for raw in msg.get("author") or []:
        if not isinstance(raw, dict):
            continue
        given = (raw.get("given") or "").strip()
        family = (raw.get("family") or "").strip()
        literal = (raw.get("name") or "").strip()
        full = f"{given} {family}".strip() if (given or family) else literal
        affs: list[str] = []
        affil_rors: list[str] = []
        for aff in raw.get("affiliation") or []:
            if isinstance(aff, dict):
                if aff.get("name"):
                    val = str(aff["name"]).strip()
                    if val and val not in affs:
                        affs.append(val)
                for ident in aff.get("id") or []:
                    if not isinstance(ident, dict):
                        continue
                    if str(ident.get("id-type") or "").upper() == "ROR":
                        rid = bare_ror_id(str(ident.get("id") or ""))
                        if rid and rid not in affil_rors:
                            affil_rors.append(rid)
            elif isinstance(aff, str) and aff.strip():
                val = aff.strip()
                if val not in affs:
                    affs.append(val)
        out.append({
            "name": full or None,
            "given": given or None,
            "family": family or None,
            "orcid": _extract_orcid(raw.get("ORCID")),
            "affiliations": affs,
            "affil_rors": affil_rors,
        })
    return out


def match_author_to_authorship(
    oa_name: str | None,
    oa_orcid: str | None,
    cr_authors: list[dict],
) -> dict | None:
    """Match one staging authorship to its corresponding Crossref author entry safely.

    Matches by exact ORCID first, then uniquely by normalized surname (+ compatible first initial
    when multiple authors share a surname). Returns None on ambiguity to avoid cross-author mismatch.
    """
    if not cr_authors:
        return None
    norm_orcid = _extract_orcid(oa_orcid)
    if norm_orcid:
        orcid_hits = [a for a in cr_authors if a.get("orcid") == norm_orcid]
        if len(orcid_hits) == 1:
            return orcid_hits[0]

    tokens = _ascii_tokens(oa_name)
    if not tokens:
        return None
    surname = tokens[-1]
    first_init = tokens[0][0] if len(tokens) > 1 else None

    same_surname = []
    for a in cr_authors:
        atoks = _ascii_tokens(a.get("family") or a.get("name"))
        if not atoks:
            continue
        if atoks[-1] == surname:
            same_surname.append(a)
    if len(same_surname) == 1:
        cand = same_surname[0]
        if first_init:
            ctoks = _ascii_tokens(cand.get("given") or cand.get("name"))
            if ctoks and ctoks[0][0] != first_init:
                return None
        return cand
    if len(same_surname) > 1 and first_init:
        narrowed = []
        for a in same_surname:
            gtoks = _ascii_tokens(a.get("given") or a.get("name"))
            if gtoks and gtoks[0][0] == first_init:
                narrowed.append(a)
        if len(narrowed) == 1:
            return narrowed[0]
    return None
