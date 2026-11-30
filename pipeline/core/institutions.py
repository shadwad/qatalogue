from __future__ import annotations

import re
import unicodedata

from pipeline.core import location_names

INSTITUTION_STOP_WORDS = frozenset({
    "the", "and", "for", "university", "institute", "technology",
    "college", "department", "school", "center", "centre",
    "laboratory", "national", "society", "research", "of",
    "sciences", "science", "faculty", "hospital", "academy",
})

# Multilingual institutional qualifiers that distinguish otherwise identically named institutions
# (e.g. "University of Michigan" vs "Michigan State University", "University of Nottingham" vs
# "Nottingham Trent University", "University of Copenhagen" vs "Copenhagen University Hospital").
_INSTITUTION_QUALIFIER_FAMILIES: dict[str, str] = {
    "state": "state",
    "staatliche": "state",
    "estatal": "state",
    "polytechnic": "polytechnic",
    "polytechnique": "polytechnic",
    "politecnico": "polytechnic",
    "politecnica": "polytechnic",
    "politechnika": "polytechnic",
    "technology": "technology",
    "technological": "technology",
    "technische": "technology",
    "technisch": "technology",
    "technologique": "technology",
    "tecnologico": "technology",
    "tecnologica": "technology",
    "tecnologia": "technology",
    "science": "science",
    "sciences": "science",
    "wissenschaft": "science",
    "wissenschaften": "science",
    "scientifique": "science",
    "scienze": "science",
    "ciencias": "science",
    "hospital": "hospital",
    "hopital": "hospital",
    "klinikum": "hospital",
    "clinic": "hospital",
    "medical": "hospital",
    "academy": "academy",
    "academie": "academy",
    "akademie": "academy",
    "accademia": "academy",
    "college": "college",
}

_EXTRA_ASCII = str.maketrans({
    "ø": "o", "Ø": "o",
    "ł": "l", "Ł": "l",
    "ß": "ss", "ẞ": "ss",
    "đ": "d", "Đ": "d",
    "ð": "d", "Ð": "d",
    "æ": "ae", "Æ": "ae",
    "œ": "oe", "Œ": "oe",
    "þ": "th", "Þ": "th",
    "ı": "i",
})

# Multilingual organization head-noun families. Two institutions with disjoint, non-empty
# families (e.g. "Institut" vs "Centre", or "Institute" vs "University") are distinct
# organization kinds even when their remaining identifying tokens coincide.
ORG_TYPE_FAMILIES: dict[str, str] = {
    "university": "university",
    "universite": "university",
    "universitat": "university",
    "universidad": "university",
    "universita": "university",
    "universidade": "university",
    "universiteit": "university",
    "uniwersytet": "university",
    "institute": "institute",
    "institut": "institute",
    "instituto": "institute",
    "istituto": "institute",
    "instytut": "institute",
    "center": "center",
    "centre": "center",
    "centro": "center",
    "zentrum": "center",
    "college": "college",
    "academy": "academy",
    "academie": "academy",
    "akademie": "academy",
    "laboratory": "laboratory",
    "laboratoire": "laboratory",
    "laboratorio": "laboratory",
    "lab": "laboratory",
    "hospital": "hospital",
    "school": "school",
    "society": "society",
    "polytechnic": "polytechnic",
}


_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}\b")
_standard_location_names: dict[str, str] | None = None
_corpus_location_names: dict[str, str] | None = None
_corpus_absent_names: frozenset[str] = frozenset()
_corpus_subdivisions: dict[str, str] = {}
_corpus_postal_prefixes: dict[tuple[str, str], str] = {}


def _ascii(text: str | None) -> str:
    folded = unicodedata.normalize("NFKD", (text or "").translate(_EXTRA_ASCII))
    return folded.encode("ascii", "ignore").decode().lower()


def _norm_tokens_str(text: str | None) -> str:
    return " ".join(re.findall(r"[a-z0-9]+", _ascii(text)))


def core_words(name: str) -> set[str]:
    words = re.findall(r"\b[a-z]{3,}\b", _ascii(name))
    return {w for w in words if w not in INSTITUTION_STOP_WORDS}


def ngrams(text: str, n=3):
    text = re.sub(r'[^a-z0-9]', '', _ascii(text))
    if len(text) < n:
        return {text}
    return {text[i:i+n] for i in range(len(text)-n+1)}


def jaccard_sim(s1: str, s2: str) -> float:
    n1, n2 = ngrams(s1), ngrams(s2)
    if not n1 or not n2:
        return 0.0
    return len(n1.intersection(n2)) / len(n1.union(n2))


def is_subset_name(short: str, long: str) -> bool:
    """True if every core word of *short* appears in *long*, or high n-gram overlap."""
    ws, wl = core_words(short), core_words(long)
    if ws and wl and ws.issubset(wl):
        return True
    return jaccard_sim(short, long) > 0.65


# Generic words that don't tell institutions apart, in the languages institution names come in.
GENERIC_NAME_WORDS = INSTITUTION_STOP_WORDS | frozenset({
    "universite", "universitat", "universidad", "universita", "universidade", "universiteit", "uniwersytet",
    "institut", "instituto", "istituto", "instytut", "de", "del", "des", "di", "du", "la", "le", "der", "fur", "und",
    "et", "y", "e", "at", "in",
    "technological", "technische", "technisch", "technologique", "tecnologico", "tecnologica", "tecnologia",
    "wissenschaft", "wissenschaften", "scientifique", "scienze", "ciencias",
    "hopital", "klinikum", "academie", "akademie", "accademia",
})


def name_words(name: str) -> frozenset[str]:
    """The words that identify an institution: accents, punctuation, word order and generic words left out."""
    out: set[str] = set()
    for w in re.findall(r"[a-z0-9]+", _ascii(name)):
        if w in GENERIC_NAME_WORDS:
            continue
        out.add(_INSTITUTION_QUALIFIER_FAMILIES.get(w, w))
    return frozenset(out)


def org_type_families(name: str) -> frozenset[str]:
    """Canonical organization-type families present in `name` (e.g. {'university'}, {'institute'})."""
    tokens = re.findall(r"[a-z0-9]+", _ascii(name))
    return frozenset(ORG_TYPE_FAMILIES[t] for t in tokens if t in ORG_TYPE_FAMILIES)


def org_types_compatible(a: str, b: str) -> bool:
    """True unless both sides specify explicit, disjoint organization types (e.g. Institute vs University)."""
    ta, tb = org_type_families(a), org_type_families(b)
    return not (ta and tb and ta.isdisjoint(tb))


def _institution_qualifiers(name: str) -> frozenset[str]:
    """Canonical distinguishing qualifier families present in `name` (state, technology, science, hospital, etc.)."""
    tokens = re.findall(r"[a-z0-9]+", _ascii(name))
    return frozenset(_INSTITUTION_QUALIFIER_FAMILIES[t] for t in tokens if t in _INSTITUTION_QUALIFIER_FAMILIES)


def _institution_qualifiers_compatible(a: str, b: str) -> bool:
    """Require parity on distinguishing institutional qualifiers (state, polytechnic, technology, science,
    hospital, academy, college) so distinct universities sharing a location token never collide."""
    return _institution_qualifiers(a) == _institution_qualifiers(b)


def same_institution_name(a: str, b: str, allow_suffix: bool = False) -> bool:
    """
    Return True when normalized identifying words (`name_words`) match exactly and neither
    organization types nor distinguishing qualifiers (state, technology, science, polytechnic,
    hospital, academy, college) contradict.

    With `allow_suffix=True`, one side may include a trailing ` - ` or `,` branch suffix when
    the base name matches; distinct suffixes on both sides never match.
    """
    wa, wb = name_words(a), name_words(b)
    if wa and wa == wb:
        return org_types_compatible(a, b) and _institution_qualifiers_compatible(a, b)
    if not wa and not wb:
        return _ascii(a).strip() == _ascii(b).strip() != ""
    if allow_suffix:
        split = lambda n: re.split(r"\s+-\s+|,", n, maxsplit=1)
        pa, pb = split(a), split(b)
        if len(pa) > 1 and len(pb) > 1:
            return False
        ba, bb = name_words(pa[0]), name_words(pb[0])
        return (
            bool(ba)
            and ba == bb
            and org_types_compatible(pa[0], pb[0])
            and _institution_qualifiers_compatible(pa[0], pb[0])
        )
    return False


def _segments_of(text: str) -> list[str]:
    """The comma/semicolon-separated segments of an affiliation, with email addresses removed."""
    return [s.strip() for s in re.split(r"[,;]", _EMAIL_RE.sub(" ", text)) if s.strip()]


def _location_name_map() -> dict[str, str]:
    """Normalized location phrase -> ISO-2 code: the table learned from the corpus once `learn_location_names` has run,
    otherwise every standard name (see `pipeline.core.location_names`)."""
    global _standard_location_names
    if _corpus_location_names is not None:
        return _corpus_location_names
    if _standard_location_names is None:
        _standard_location_names = location_names.standard_names(_norm_tokens_str)
    return _standard_location_names


def registry_places(conn) -> list[tuple[str, str]]:
    """(place name, ISO-2 code) for the city and region ROR gives each institution in `conn` that has a ROR id."""
    from pipeline.clients import ror_client

    ror_ids = [ror for (ror,) in conn.execute("SELECT DISTINCT ror FROM institutions WHERE ror IS NOT NULL AND ror <> ''")]
    places: list[tuple[str, str]] = []
    for profile in ror_client.load_local_ror_profiles(ror_ids).values():
        for location in profile.get("locations") or []:
            details = location.get("geonames_details") or {}
            code = details.get("country_code")
            for name in (details.get("name"), details.get("country_subdivision_name")):
                if name and code:
                    places.append((name, code))
    return places


def learn_location_names(conn, places: list[tuple[str, str]] | None = None) -> dict[str, int]:
    """Learn the location-name and fallback tables from the corpus in `conn` (a staging connection).

    Call it once before the stages that read location hints. A corpus too small to learn from keeps the standard table.
    `places` defaults to `registry_places(conn)`.
    """
    global _corpus_location_names, _corpus_absent_names
    global _corpus_subdivisions, _corpus_postal_prefixes
    tables = location_names.corpus_tables(
        conn,
        _norm_tokens_str,
        _plain_segment,
        _segments_of,
        excluded_words=frozenset(ORG_TYPE_FAMILIES),
        places=registry_places(conn) if places is None else places,
    )
    _corpus_location_names = tables.names
    _corpus_absent_names = tables.absent
    _corpus_subdivisions = tables.subdivisions
    _corpus_postal_prefixes = tables.postal_prefixes
    return tables.stats


def forget_corpus_location_names() -> None:
    """Go back to the standard table (for callers that learned from a corpus they no longer use)."""
    global _corpus_location_names, _corpus_absent_names
    global _corpus_subdivisions, _corpus_postal_prefixes
    _corpus_location_names = None
    _corpus_absent_names = frozenset()
    _corpus_subdivisions = {}
    _corpus_postal_prefixes = {}


def _plain_segment(segment: str) -> str:
    """A segment as plain words: postal codes dropped and the dots of abbreviations closed up ("U.S.A." -> "USA")."""
    text = re.sub(r"\b([A-Za-z])\.(?=[A-Za-z]\b)", r"\1", segment).replace(".", "")
    return _norm_tokens_str(re.sub(r"\b[0-9][0-9\- ]*\b", " ", text))


_ABSENT = ""


def _segment_code(seg: str, cmap: dict[str, str]) -> str | None:
    """Return the ISO-2 code matched by `seg` (whole segment or longest known suffix), or `_ABSENT` if masked."""
    norm = _norm_tokens_str(seg)
    if not norm:
        return None
    plain = _plain_segment(seg)
    if norm in cmap:
        return cmap[norm]
    if plain in cmap:
        return cmap[plain]
    longer_absent = norm in _corpus_absent_names or plain in _corpus_absent_names
    tokens = norm.split()
    for span in (5, 4, 3, 2, 1):
        if len(tokens) < span:
            continue
        tail = " ".join(tokens[-span:])
        if location_names.is_short(tail):
            continue
        if tail in cmap:
            return _ABSENT if longer_absent else cmap[tail]
        longer_absent = longer_absent or tail in _corpus_absent_names
    # Short abbreviations match only after a 2-letter subdivision code or 4-5 digit postal code.
    if len(tokens) >= 2 and tokens[-1] in cmap and re.fullmatch(r"[a-z]{2}|\d{4,5}", tokens[-2]):
        return _ABSENT if longer_absent else cmap[tokens[-1]]
    return None


def _match_segment_location(seg: str, cmap: dict[str, str]) -> str | None:
    return _segment_code(seg, cmap) or None


# (key, names, sources): keep references to the source objects so their ids stay valid while cached.
_reading_order: tuple[tuple[int, ...], list[tuple[str, str | None]], tuple] | None = None


def _names_longest_first(cmap: dict[str, str]) -> list[tuple[str, str | None]]:
    """Return phrases to scan in running text, longest first; absent names map to None to mask shorter substrings."""
    global _reading_order
    sources = (cmap, _corpus_absent_names)
    key = (*map(id, sources), len(cmap))
    if _reading_order is not None and _reading_order[0] == key:
        return _reading_order[1]
    names: list[tuple[str, str | None]] = [(p, c) for p, c in cmap.items() if not location_names.is_short(p)]
    names += [
        (p, None) for p in _corpus_absent_names
        if p not in cmap and not location_names.is_short(p)
    ]
    names.sort(key=lambda pair: -len(pair[0]))
    _reading_order = (key, names, sources)
    return names


def _codes_in_text(text: str, cmap: dict[str, str]) -> list[str]:
    """The codes named anywhere in `text`, longest names first: a name read once is not read again inside a shorter one."""
    padded = f" {_norm_tokens_str(text)} "
    codes: list[str] = []
    for phrase, code in _names_longest_first(cmap):
        needle = f" {phrase} "
        if needle in padded:
            padded = padded.replace(needle, " ")
            if code is not None:
                codes.append(code)
    return codes


def _fallback_location_hint(stripped: str, segments: list[str]) -> str | None:
    """Fallback location hint from corpus-learned postal prefixes or subdivision segments."""
    if _corpus_postal_prefixes:
        for m in location_names.POSTAL_SUBDIV_RE.finditer(stripped):
            code = _corpus_postal_prefixes.get((m.group(1).upper(), m.group(2)))
            if code:
                return code
    if _corpus_subdivisions and len(segments) >= 2:
        for seg in reversed(segments[1:]):
            code = _corpus_subdivisions.get(_plain_segment(seg))
            if code:
                return code
    return None


def detect_location_hint(text: str | None) -> str | None:
    """Return an ISO-2 location code if `text` clearly names a location (checking trailing segments first)."""
    if not text:
        return None
    # Strip email addresses so trailing corresponding-author emails don't mask location segments.
    stripped = _EMAIL_RE.sub(" ", text)
    cmap = _location_name_map()
    segments = [s.strip() for s in re.split(r"[,;]", stripped) if s.strip()]
    # Check trailing segments first: printed affiliations usually end with the location.
    for seg in reversed(segments):
        matched_code = _segment_code(seg, cmap)
        if matched_code == _ABSENT:
            return None
        if matched_code is not None:
            return matched_code
    # Whole-string fallback: match longest phrases first and accept only an unambiguous location.
    whole_codes = set(_codes_in_text(stripped, cmap))
    if len(whole_codes) == 1:
        return next(iter(whole_codes))
    if len(whole_codes) > 1:
        return None
    return _fallback_location_hint(stripped, segments)


def detect_all_location_hints(text: str | None) -> set[str]:
    """Return every ISO-2 location code explicitly named anywhere in `text` (handles compound 'A and B' strings)."""
    if not text:
        return set()
    stripped = _EMAIL_RE.sub(" ", text)
    cmap = _location_name_map()
    hints: set[str] = set()

    # Split on both comma/semicolon and coordinating ' and ' so compound strings like
    # "..., MD 20742, USA and ICFO ..., Spain" surface both locations cleanly.
    raw_clauses = [c.strip() for c in re.split(r"\s+\band\b\s+", stripped, flags=re.I) if c.strip()]
    clauses_without_explicit: list[tuple[str, list[str]]] = []
    for clause in raw_clauses:
        segs = [s.strip() for s in re.split(r"[,;]", clause) if s.strip()]
        clause_found = False
        for seg in segs:
            code = _segment_code(seg, cmap)
            if code == _ABSENT:
                clause_found = True
            elif code is not None:
                hints.add(code)
                clause_found = True
        if not clause_found:
            clauses_without_explicit.append((clause, segs))

    hints.update(_codes_in_text(stripped, cmap))

    for clause, segs in clauses_without_explicit:
        fallback = _fallback_location_hint(clause, segs)
        if fallback:
            hints.add(fallback)

    primary = detect_location_hint(text)
    if primary:
        hints.add(primary)
    return hints


def raw_string_mentions_location(
    text: str | None,
    location_code: str | None,
    city: str | None = None,
    *,
    other_city: str | None = None,
) -> bool:
    """True when `text` explicitly confirms `(location_code, city)` rather than contradicting it.

    If `text` names a location explicitly, that location is authoritative (so "MIT, Cambridge, USA"
    does not confirm GB even though Cambridge is also a city in GB). Otherwise, a distinctive city
    name (>=5 chars and different from `other_city`) confirms the location.
    """
    if not text:
        return False
    hint = detect_location_hint(text)
    if hint is not None:
        return bool(location_code and hint.upper() == location_code.upper())
    norm_city = _norm_tokens_str(city)
    if len(norm_city) < 5:
        return False
    if other_city and _norm_tokens_str(other_city) == norm_city:
        return False
    padded = f" {_norm_tokens_str(text)} "
    return f" {norm_city} " in padded
