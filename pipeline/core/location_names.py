"""Location names mapped to ISO-2 codes from Unicode CLDR and corpus affiliation strings."""
from __future__ import annotations

import collections
import dataclasses
import functools
import json
import os
import re
from pathlib import Path
from typing import Callable, Iterable

CLDR_ROOT = Path(os.environ.get("CLDR_ROOT") or Path(__file__).resolve().parents[2] / "node_modules")

_JOINERS = frozenset({"and", "of", "the"})

MIN_ROWS = 20             # rows a printed phrase needs before the corpus can vouch for, or against, it
MIN_SHARE = 0.9           # share of those rows that must agree on one location for a phrase to be learned
MIN_INSTITUTIONS = 5      # a location's name is shared by many institutions; an organization's own name is not
MIN_FINAL_SHARE = 0.9     # a location's name ends an affiliation; an organization's name also sits in the middle of one
MAX_WORDS = 10            # longest printed phrase worth counting
CONTRADICTED_BELOW = 0.5  # a standard name whose own location covers less than this share of its rows is dropped
MIN_CORPUS_ROWS = 2000    # below this the corpus is too small to learn from, and the full standard table is used
MIN_POSTAL_ROWS = 5       # rows a (subdivision-code, 2-digit postal prefix) pair needs before it is learned
MIN_POSTAL_INSTITUTIONS = 2
MAX_SUBDIVISION_WORDS = 3

POSTAL_SUBDIV_RE = re.compile(r"(?:^|[,\s])([A-Z]{2,3})\s+(\d{2})\d{2,4}(?:-\d{4})?(?=\b|$)")


def is_short(phrase: str) -> bool:
    """Phrases of three letters or fewer are too easily part of other text, so they only match a whole segment."""
    return len(phrase.replace(" ", "")) <= 3


def _missing(path: Path) -> FileNotFoundError:
    return FileNotFoundError(f"{path} is missing: run `make setup` (or `npm ci`) so the pinned CLDR packages are installed.")


@functools.lru_cache(maxsize=1)
def _code_mappings() -> dict[str, dict]:
    """CLDR's code mappings (`_numeric`, `_alpha3`, ...)."""
    path = CLDR_ROOT / "cldr-core" / "supplemental" / "codeMappings.json"
    if not path.exists():
        raise _missing(path)
    return json.loads(path.read_text(encoding="utf-8"))["supplemental"]["codeMappings"]


@functools.lru_cache(maxsize=1)
def _valid_locations() -> frozenset[str]:
    """Active leaf regions under World (001) that carry a numeric code in CLDR's code mappings."""
    path = CLDR_ROOT / "cldr-core" / "supplemental" / "territoryContainment.json"
    if not path.exists():
        raise _missing(path)
    containment = json.loads(path.read_text(encoding="utf-8"))["supplemental"]["territoryContainment"]
    mappings = _code_mappings()
    parents: dict[str, list[str]] = collections.defaultdict(list)
    for group, data in containment.items():
        if group.endswith("-status-deprecated"):
            continue
        for child in data.get("_contains", ()):
            parents[child].append(group)

    def in_world(code: str) -> bool:
        seen: set[str] = set()
        stack = [code]
        while stack:
            for parent in parents.get(stack.pop(), ()):
                if parent not in seen:
                    seen.add(parent)
                    stack.append(parent)
        return "001" in seen

    return frozenset(
        code
        for code, entry in mappings.items()
        if re.fullmatch(r"[A-Z]{2}", code)
        and code not in containment
        and entry.get("_numeric")
        and in_world(code)
    )


@functools.lru_cache(maxsize=1)
def _location_labels() -> dict[str, list[str]]:
    """Every English label CLDR gives each location (long, short and variant forms, across the English locales)."""
    root = CLDR_ROOT / "cldr-localenames-full" / "main"
    if not root.is_dir():
        raise _missing(root)
    valid = _valid_locations()
    labels: dict[str, list[str]] = collections.defaultdict(list)
    for locale in sorted(p.name for p in root.iterdir() if p.name == "en" or p.name.startswith("en-")):
        path = root / locale / "territories.json"
        if not path.exists():
            continue
        names = json.loads(path.read_text(encoding="utf-8"))["main"][locale]["localeDisplayNames"]["territories"]
        for key, label in names.items():
            code = key.split("-alt-")[0]
            if code in valid and label not in labels[code]:
                labels[code].append(label)
    if not labels:
        raise _missing(root / "en" / "territories.json")
    return dict(labels)


@functools.lru_cache(maxsize=1)
def _alpha3() -> dict[str, str]:
    """ISO alpha-3 code (lowercase) -> alpha-2 code, from CLDR's code mappings."""
    return {m["_alpha3"].lower(): code for code, m in _code_mappings().items() if m.get("_alpha3") and code in _location_labels()}


@functools.lru_cache(maxsize=1)
def _subdivision_codes() -> dict[str, frozenset[str]]:
    """Location alpha-2 -> lowercase 2-3 letter ISO 3166-2 subdivision suffix codes from CLDR."""
    path = CLDR_ROOT / "cldr-core" / "supplemental" / "subdivisionContainment.json"
    if not path.exists():
        raise _missing(path)
    data = json.loads(path.read_text(encoding="utf-8"))["supplemental"]["subdivisionContainment"]
    valid = _valid_locations()
    out: dict[str, frozenset[str]] = {}
    for code, entry in data.items():
        if code not in valid:
            continue
        prefix = code.lower()
        suffixes = frozenset(
            sub[2:]
            for sub in entry.get("_contains", ())
            if isinstance(sub, str) and sub.startswith(prefix) and re.fullmatch(r"[a-z]{2,3}", sub[2:])
        )
        if suffixes:
            out[code] = suffixes
    return out


@functools.lru_cache(maxsize=1)
def _all_subdivision_codes() -> frozenset[str]:
    """All lowercase 2-3 letter CLDR subdivision suffix codes across every valid location."""
    return frozenset().union(*_subdivision_codes().values())


def subdivision_codes(code: str | None) -> frozenset[str]:
    """Lowercase 2-3 letter ISO 3166-2 subdivision suffixes for `code` from CLDR (empty when unknown)."""
    if not code:
        return frozenset()
    return _subdivision_codes().get(code.upper(), frozenset())


def standard_names(norm: Callable[[str], str], observed: set[str] | None = None) -> dict[str, str]:
    """Normalized phrase -> code from CLDR, for the locations in `observed` (all locations when None).

    Phrases shared by multiple locations are omitted.
    """
    owners: dict[str, set[str]] = collections.defaultdict(set)

    def add(phrase: str, code: str) -> None:
        if phrase:
            owners[phrase].add(code)

    for code, labels in _location_labels().items():
        if observed is not None and code not in observed:
            continue
        for label in labels:
            for phrase in (norm(label.replace("&", " and ")), norm(label.replace("&", " "))):
                add(phrase, code)
                if " " in phrase:
                    add(phrase.replace(" ", ""), code)
        words = [w for w in norm(labels[0].replace("&", " and ")).split() if w not in _JOINERS]
        if len(words) == 3:
            add("".join(w[0] for w in words), code)
    for alpha3, code in _alpha3().items():
        if observed is None or code in observed:
            add(alpha3, code)
    return {phrase: next(iter(codes)) for phrase, codes in owners.items() if len(codes) == 1}


def _iso_codes() -> dict[str, str]:
    """Every alpha-2 and alpha-3 code (lowercase) -> the location it belongs to."""
    codes = {code.lower(): code for code in _location_labels()}
    codes.update(_alpha3())
    return codes


# phrase -> code -> [rows, institutions]
Evidence = dict[str, dict[str, list]]
PostalEvidence = dict[tuple[str, str], dict[str, list]]


def _bump(table: dict, key, code: str, institution: str) -> None:
    entry = table.setdefault(key, {}).setdefault(code, [0, set()])
    entry[0] += 1
    entry[1].add(institution)


class Observations:
    """Segment counts gathered from single-affiliation rows with ROR-backed institutions.

      * seen: final and penultimate segments (used to drop contradicted standard names);
      * tails: final segments (candidate corpus location names);
      * subdivisions: non-initial segments right before a matching location segment (fallback subdivisions);
      * postal_prefixes: (subdivision code, 2-digit postal prefix) pairs validated against CLDR ISO 3166-2
        subdivisions (fallback postal hints);
      * middles: how often a phrase appears in a non-final segment.
    """

    def __init__(self) -> None:
        self.seen: Evidence = {}
        self.tails: Evidence = {}
        self.subdivisions: Evidence = {}
        self.postal_prefixes: PostalEvidence = {}
        self.middles: collections.Counter = collections.Counter()
        self.rows = 0


def gather_evidence(
    conn, plain: Callable[[str], str], segments_of: Callable[[str], list[str]], standard: dict[str, str],
) -> Observations:
    """Count trailing segments of single-affiliation rows; see `Observations`."""
    institutions = {
        inst_id: code.upper()
        for inst_id, code, ror in conn.execute("SELECT inst_id, location_code, ror FROM institutions")
        if code and ror
    }
    all_subs = _all_subdivision_codes()
    obs = Observations()
    for many, one, openalex_id, corrected_id in conn.execute(
        "SELECT raw_affiliation_strings, raw_affiliation_string, openalex_institution_id, corrected_institution_id "
        "FROM authorships"
    ):
        institution = corrected_id or openalex_id
        code = institutions.get(institution)
        if code is None:
            continue
        values: list[str] = []
        if many:
            try:
                values = [v for v in json.loads(many) if isinstance(v, str)]
            except (TypeError, ValueError):
                values = []
        if not values and one:
            values = [one]
        if len(values) != 1:
            continue
        raw_segments = segments_of(values[0])
        segments = [plain(s) for s in raw_segments]
        if not segments or not segments[-1] or len(segments[-1].split()) > MAX_WORDS:
            continue
        obs.rows += 1
        tail, before = segments[-1], (segments[-2] if len(segments) > 1 else "")
        for middle in segments[:-1]:
            obs.middles[middle] += 1
        _bump(obs.seen, tail, code, institution)
        _bump(obs.tails, tail, code, institution)
        if before and len(before.split()) <= MAX_WORDS:
            _bump(obs.seen, before, code, institution)
            if len(segments) >= 3 and standard.get(tail) == code and before not in standard and not is_short(before):
                _bump(obs.subdivisions, before, code, institution)
        for raw_seg in raw_segments:
            for match in POSTAL_SUBDIV_RE.finditer(raw_seg):
                sub_code = match.group(1).lower()
                if sub_code in all_subs:
                    _bump(obs.postal_prefixes, (sub_code.upper(), match.group(2)), code, institution)
    return obs


def _rows(by_code: dict[str, list]) -> int:
    return sum(entry[0] for entry in by_code.values())


def _leading(by_code: dict[str, list]) -> str:
    return max(by_code, key=lambda c: by_code[c][0])


def learn(obs: Observations, standard: dict[str, str]) -> tuple[dict[str, str], list[str]]:
    """Return `(table, dropped)` from `standard` and corpus `obs`.

    Drops standard names contradicted by the corpus (`CONTRADICTED_BELOW`), and adds frequent final-segment
    phrases (`MIN_ROWS`, `MIN_SHARE`, `MIN_INSTITUTIONS`, `MIN_FINAL_SHARE`) that do not collide with another
    ISO code or with a more frequent longer tail pointing elsewhere.
    """
    table = dict(standard)
    dropped = []
    for phrase, code in standard.items():
        by_code = obs.seen.get(phrase)
        if by_code and _rows(by_code) >= MIN_ROWS and by_code.get(code, [0])[0] / _rows(by_code) < CONTRADICTED_BELOW:
            dropped.append(phrase)
            del table[phrase]
    iso = _iso_codes()
    learned: dict[str, str] = {}

    def candidate(by_code: dict[str, list]) -> str | None:
        total = _rows(by_code)
        code = _leading(by_code)
        return code if total >= MIN_ROWS and by_code[code][0] / total >= MIN_SHARE else None

    def acceptable(phrase: str, code: str) -> bool:
        return not (is_short(phrase) and iso.get(phrase.replace(" ", ""), code) != code)

    for phrase, by_code in obs.tails.items():
        code = candidate(by_code)
        if code is None or phrase in standard or len(by_code[code][1]) < MIN_INSTITUTIONS or not acceptable(phrase, code):
            continue
        if _rows(by_code) / (_rows(by_code) + obs.middles[phrase]) >= MIN_FINAL_SHARE:
            learned[phrase] = code

    totals = {phrase: _rows(by_code) for phrase, by_code in obs.tails.items()}
    for phrase in list(learned):
        phrase_total = totals.get(phrase, 0)
        if any(
            longer != phrase and longer.endswith(" " + phrase) and totals[longer] >= phrase_total
            and _leading(by_code) != learned[phrase]
            for longer, by_code in obs.tails.items()
        ):
            del learned[phrase]

    table.update(learned)
    return table, dropped


def learn_fallbacks(
    obs: Observations,
    table: dict[str, str],
    *,
    excluded_words: frozenset[str] = frozenset(),
) -> tuple[dict[str, str], dict[tuple[str, str], str]]:
    """Learn fallback subdivision names and (subdivision, postal-prefix) pairs."""
    subdivisions: dict[str, str] = {}
    for phrase, by_code in obs.subdivisions.items():
        if phrase in table or is_short(phrase) or len(phrase.split()) > MAX_SUBDIVISION_WORDS:
            continue
        if excluded_words and (set(phrase.split()) & excluded_words):
            continue
        total = _rows(by_code)
        code = _leading(by_code)
        if total >= MIN_ROWS and by_code[code][0] / total >= MIN_SHARE and len(by_code[code][1]) >= MIN_INSTITUTIONS:
            subdivisions[phrase] = code

    sub_codes = _subdivision_codes()
    postal_prefixes: dict[tuple[str, str], str] = {}
    for key, by_code in obs.postal_prefixes.items():
        sub_code, _prefix = key
        total = _rows(by_code)
        code = _leading(by_code)
        if (
            total >= MIN_POSTAL_ROWS
            and by_code[code][0] / total >= MIN_SHARE
            and len(by_code[code][1]) >= MIN_POSTAL_INSTITUTIONS
            and sub_code.lower() in sub_codes.get(code, ())
        ):
            postal_prefixes[key] = code

    return subdivisions, postal_prefixes


def place_names(
    places: Iterable[tuple[str, str]],
    norm: Callable[[str], str],
    *tables: dict[str, str],
) -> dict[str, str]:
    """Registry place names that contain another location's name, mapped to the place's own location code.

    `places` holds (name, ISO-2 code) pairs, such as the city and region ROR gives each institution. A place name with a
    different location's name from `tables` inside it, as whole words, is the longer name of the two, so it is read as
    its own location. A name that is itself a location's name, or that places under several codes share, is left out.
    """
    owners: dict[str, set[str]] = collections.defaultdict(set)
    for name, code in places:
        phrase = norm(name or "")
        if phrase and code:
            owners[phrase].add(code.upper())
    out: dict[str, str] = {}
    for phrase, codes in owners.items():
        if len(codes) != 1 or any(phrase in table for table in tables):
            continue
        code = next(iter(codes))
        words = phrase.split()
        inner = [
            " ".join(words[i:j]) for i in range(len(words)) for j in range(i + 1, len(words) + 1) if j - i < len(words)
        ]
        if any(not is_short(part) and table.get(part, code) != code for part in inner for table in tables):
            out[phrase] = code
    return out


@dataclasses.dataclass(frozen=True)
class CorpusTables:
    """Location lookup tables derived from a corpus."""
    names: dict[str, str] | None
    absent: frozenset[str]
    subdivisions: dict[str, str]
    postal_prefixes: dict[tuple[str, str], str]
    stats: dict[str, int]


def corpus_tables(
    conn,
    norm: Callable[[str], str],
    plain: Callable[[str], str],
    segments_of: Callable[[str], list[str]],
    *,
    excluded_words: frozenset[str] = frozenset(),
    places: Iterable[tuple[str, str]] = (),
) -> CorpusTables:
    """Build corpus location-name and fallback tables from staging data."""
    observed = {code.upper() for (code,) in conn.execute("SELECT DISTINCT location_code FROM institutions") if code}
    everywhere = standard_names(norm)
    obs = gather_evidence(conn, plain, segments_of, everywhere)
    if obs.rows < MIN_CORPUS_ROWS:
        return CorpusTables(None, frozenset(), {}, {}, {"rows": obs.rows})
    standard = standard_names(norm, observed)
    table, dropped = learn(obs, standard)
    kept = len(standard) - len(dropped)
    learned = len(table) - kept
    named_places = place_names(places, norm, everywhere, table)
    table.update(named_places)
    absent = frozenset(
        phrase for phrase, code in everywhere.items()
        if code not in observed and phrase not in table
    )
    subdivisions, postal_prefixes = learn_fallbacks(obs, table, excluded_words=excluded_words)
    return CorpusTables(table, absent, subdivisions, postal_prefixes, {
        "rows": obs.rows,
        "locations": len(observed & set(_location_labels())),
        "standard": kept,
        "dropped": len(dropped),
        "learned": learned,
        "places": len(named_places),
        "absent": len(absent),
        "subdivisions": len(subdivisions),
        "postal_prefixes": len(postal_prefixes),
    })


def corpus_names(
    conn, norm: Callable[[str], str], plain: Callable[[str], str], segments_of: Callable[[str], list[str]],
) -> tuple[dict[str, str] | None, dict[str, int]]:
    """The name table for this corpus, and counts describing it; the table is None when the corpus is too small."""
    tables = corpus_tables(conn, norm, plain, segments_of)
    return tables.names, tables.stats
