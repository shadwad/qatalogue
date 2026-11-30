"""Shared identifier normalization, checksum validation, and script helpers.

Single source of truth for DOI, arXiv ID, ORCID (with ISO 7064 Mod 11-2 checksum),
repository registrant prefixes, and Unicode-complete Latin-name detection across all
pipeline clients and stages.
"""
from __future__ import annotations

import re
import unicodedata

ORCID_RE = re.compile(r"(\d{4}-\d{4}-\d{4}-\d{3}[\dXx])")

_DOI_PREFIXES = (
    "https://doi.org/",
    "http://doi.org/",
    "https://dx.doi.org/",
    "http://dx.doi.org/",
    "doi:",
)

_ARXIV_DOI_RE = re.compile(r"10\.48550/arxiv\.([^\s/?#]+)", re.I)
_ARXIV_URL_RE = re.compile(r"arxiv\.org/(?:abs|pdf)/([^\s/?#]+?)(?:\.pdf)?$", re.I)
_ARXIV_OAI_RE = re.compile(r"^oai:arxiv\.org:([^\s]+)$", re.I)
_ARXIV_ID_STRICT_RE = re.compile(r"^(\d{4}\.\d{4,5}|[a-z\-]+(?:\.[a-z\-]+)?/\d{7})$", re.I)
_ARXIV_ID_SEARCH_RE = re.compile(
    r"(?:arxiv\s*:\s*|arxiv\.org/(?:abs|pdf)/|10\.48550/arxiv\.|oai:arxiv\.org:)"
    r"(\d{4}\.\d{4,5}|[a-z\-]+(?:\.[a-z\-]+)?/\d{7})(?:v\d+)?",
    re.I,
)

# Institutional and preprint repository DOI registrant prefixes (not canonical journal DOIs).
REPO_PREFIXES: frozenset[str] = frozenset({
    "10.5281",   # Zenodo
    "10.18154",  # RWTH Aachen
    "10.34734",  # FZJ Julich
    "10.15120",  # GSI
    "10.3204",   # DESY pubdb
    "10.2172",   # OSTI
    "10.48550",  # arXiv DOI
    "10.6084",   # Figshare
    "10.17632",  # Mendeley Data
    "10.7910",   # Dataverse
})


_PMID_RE = re.compile(r"(\d+)$")
_PMCID_RE = re.compile(r"(PMC\d+)", re.I)


def short_id(raw: str | None) -> str:
    """The last path segment of an OpenAlex, ORCID or ROR URL (``https://openalex.org/W1`` -> ``W1``); ``""`` for none."""
    return (raw or "").rstrip("/").split("/")[-1]


def normalize_pmid(raw: str | None) -> str | None:
    """The PubMed id at the end of ``raw`` (a bare id or a pubmed.ncbi.nlm.nih.gov URL), or ``None``."""
    m = _PMID_RE.search(str(raw or "").strip().rstrip("/"))
    return m.group(1) if m else None


def normalize_pmcid(raw: str | None) -> str | None:
    """The uppercase PubMed Central id (``PMC123``) in ``raw``, or ``None``."""
    m = _PMCID_RE.search(str(raw or "").strip())
    return m.group(1).upper() if m else None


def normalize_doi(raw: str | None) -> str:
    """Return a bare lowercase DOI string (or ``""`` when empty/invalid)."""
    doi = (raw or "").strip().lower()
    for prefix in _DOI_PREFIXES:
        if doi.startswith(prefix):
            doi = doi[len(prefix):].strip()
    return doi.rstrip(".")


def normalize_doi_or_none(raw: str | None) -> str | None:
    """Return a bare lowercase DOI string, or ``None`` when empty."""
    return normalize_doi(raw) or None


def is_repository_doi(doi: str | None) -> bool:
    """True when ``doi`` belongs to a known institutional/preprint repository registrant prefix."""
    norm = normalize_doi(doi)
    return bool(norm) and norm.split("/", 1)[0] in REPO_PREFIXES


def is_valid_orcid_checksum(orcid: str | None) -> bool:
    """Validate an ORCID iD's ISO 7064 (Mod 11-2) check digit."""
    if not orcid:
        return False
    m = ORCID_RE.search(orcid)
    if not m:
        return False
    digits = m.group(1).replace("-", "").upper()
    total = 0
    for ch in digits[:15]:
        total = (total + int(ch)) * 2
    remainder = total % 11
    result = (12 - remainder) % 11
    expected = "X" if result == 10 else str(result)
    return digits[15] == expected


def normalize_orcid(raw: str | None, *, validate_checksum: bool = False) -> str | None:
    """Extract a canonical 16-char uppercase ORCID iD (``0000-0000-0000-0000``) or ``None``.

    When ``validate_checksum=True``, rejects malformed check digits per ISO 7064 Mod 11-2.
    """
    if not isinstance(raw, str):
        return None
    m = ORCID_RE.search(raw)
    if not m:
        return None
    oid = m.group(1).upper()
    if validate_checksum and not is_valid_orcid_checksum(oid):
        return None
    return oid


def clean_arxiv_id(raw: str | None) -> str | None:
    """Extract a canonical lowercase version-stripped arXiv ID (new or legacy style), or ``None``."""
    if not raw or not isinstance(raw, str):
        return None
    s = raw.strip()
    if not s:
        return None
    m = _ARXIV_DOI_RE.search(s) or _ARXIV_URL_RE.search(s) or _ARXIV_OAI_RE.match(s)
    if m:
        cand = m.group(1)
    else:
        cand = re.sub(r"^arxiv\s*:\s*", "", s, flags=re.I)
    cand = re.sub(r"\.pdf$", "", cand.strip(), flags=re.I)
    cand = re.sub(r"v\d+$", "", cand.strip(), flags=re.I)
    if _ARXIV_ID_STRICT_RE.match(cand):
        return cand.lower()
    m_search = _ARXIV_ID_SEARCH_RE.search(s)
    if m_search:
        return m_search.group(1).lower()
    return None


def is_latin_name(name: str | None) -> bool:
    """True when ``name`` has at least one letter and every alphabetic character is Latin-script.

    Uses Unicode character names so accented Latin (e.g. Ł, Ż, é, ø) passes while Cyrillic,
    Greek, CJK, Hangul, Hebrew, Arabic, Devanagari, and mixed-script strings return False.
    """
    if not name or not isinstance(name, str):
        return False
    has_letter = False
    for ch in name:
        if ch.isalpha():
            has_letter = True
            if "LATIN" not in unicodedata.name(ch, ""):
                return False
    return has_letter
