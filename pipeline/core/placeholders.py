"""Placeholder and consortium author names (e.g., "Anonymous", "Google Quantum AI", "ATLAS Collaboration").

Placeholder records are never merged and are excluded from researcher lists, search, and researcher counts,
while their authorships still count toward paper totals and institutional attribution.
"""
import re
import unicodedata

PLACEHOLDER_NAMES = frozenset({
    "anonymous",
    "anon",
    "unknown",
    "unknown author",
    "author unknown",
    "no author",
    "not available",
    "n a",
    "na",
    "none",
    "null",
    "et al",
})

CONSORTIUM_PATTERNS = (
    re.compile(r"\band collaborators\b"),
    re.compile(r"\bcollaboration$"),
    re.compile(r"\bconsortium$"),
    re.compile(r"^members of\b"),
    re.compile(r"^google (?:ai )?quantum(?: ai)?$"),
    re.compile(r"^microsoft(?:\s+azure)?\s+quantum\b"),
    re.compile(r"^ibm\s+quantum\b"),
    re.compile(r"^aws\s+center\s+for\s+quantum\s+computing\b"),
    re.compile(r"quantum\s+team\b"),
    re.compile(r"\b(?:working|study|research) group$"),
    re.compile(r"\b(?:project|research|hardware|software|engineering|theory|experimental|development)\s+team$"),
)


def normalise_name(name: str | None) -> str:
    """Casefold and strip punctuation while preserving letters across non-Latin scripts (Cyrillic, CJK, Greek)."""
    if not name:
        return ""
    folded = unicodedata.normalize("NFKC", name).casefold()
    return " ".join(re.sub(r"[\W_]+", " ", folded).split())


def is_consortium_name(name: str | None) -> bool:
    """True for collective/consortium author lines (e.g. 'Google Quantum AI', 'ATLAS Collaboration')."""
    normalised = normalise_name(name)
    if not normalised:
        return False
    return any(pat.search(normalised) for pat in CONSORTIUM_PATTERNS)


def is_placeholder_name(name: str | None) -> bool:
    """True for empty names, stand-ins ('Anonymous', 'N/A'), and collective/consortium lines."""
    normalised = normalise_name(name)
    return normalised == "" or normalised in PLACEHOLDER_NAMES or any(pat.search(normalised) for pat in CONSORTIUM_PATTERNS)
