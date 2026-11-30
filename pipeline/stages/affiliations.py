"""
Recover institutions for authorships that OpenAlex left unmatched (or partially matched) using printed
affiliation strings, and quarantine oversized (>15) affiliation-list anomalies:

  1. exact normalized string matching at >= 90% agreement elsewhere in staging;
  2. curated QIST industry/research aliases (`data/institution_aliases.json`);
  3. normalized organization segments (first comma segment, then remaining segments against known
     segment-0 organizations and unique staging display names);
  4. ROR affiliation lookup (offline ROR v2 bulk dump when indexed, then live/cached ROR API with
     whole-phrase, token-subset + org-type, or location-confirmed acronym verification);
  5. secondary-affiliation recovery on multi-affiliation rows using fast local tiers (no HTTP).

Results are written to staging.recovered_affiliations and staging.anomalous_affiliations after reset_decisions().
An institution that no source places (a curated alias entry) takes the location its printed affiliations name
(`locate_unregistered_institutions`).
"""
from __future__ import annotations

import json
import logging
import math
import os
import re
import unicodedata
from collections import Counter, defaultdict
from pathlib import Path

from pipeline.clients import ror_client
from pipeline.core import location_names
from pipeline.core.institutions import detect_location_hint, name_words, org_types_compatible
from pipeline.db.connection import open_staging

logger = logging.getLogger("merge.affiliations")

AGREEMENT = 0.9   # share of a string's matched occurrences that must name the institution
MIN_STRING_USES = 3
MIN_ORGANIZATION_USES = 3
WILSON_Z = 1.96   # 95% confidence level
WILSON_MIN_LOWER = 0.43  # Wilson 95% lower bound: passes 3/3 (0.438) & 9/10 (0.596), blocks 1/1 (0.207) & 2/2 (0.342)
MAX_AFFILIATIONS_PER_AUTHOR_PAPER = 15

_DEFAULT_ALIASES_PATH = Path(__file__).resolve().parents[2] / "data/institution_aliases.json"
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
    "’": " ", "‘": " ", "–": " ", "—": " ",
})
_FOOTNOTE_PREFIX = re.compile(r"^\s*(?:[*†‡§]+|\d+\s*[.)]\s*|\d+(?=[A-Z][a-z])|[a-z]\)\s*)")
_LAB_ABBREV = re.compile(r"\blab\b")
_UPPER_ACRONYM = re.compile(r"\b[A-Z]{2,8}\b")
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}\b")
_EMAIL_LABEL_RE = re.compile(r"\b(?:e-?mail|electronic\s+address)\s*:?\s*", re.I)
_URL_RE = re.compile(r"https?://\S+|www\.\S+", re.I)
_PSEUDO_JOURNAL_URL_RE = re.compile(
    r"(?:https?://)?(?:www\.)?(?:nature\.com/nature[a-z0-9_-]*|science\.org/|journals\.aps\.org/|quantum-journal\.org/)",
    re.I,
)
_CORPORATE_SUFFIX_SEGMENTS = frozenset({
    "inc", "ltd", "limited", "llc", "corp", "corporation", "gmbh",
    "bv", "b v", "sa", "s a", "sas", "ag", "plc", "co", "co ltd", "pty ltd",
})
_DEDUP_STOPWORDS = frozenset({
    "and", "the", "of", "in", "at", "for", "de", "la", "le", "du", "des", "et", "von", "der", "und",
    "dept", "department",
})
_HAL_DEDUP_JACCARD = 0.80
_BARE_DEPT_SEG_RE = re.compile(
    r"^(?:(?:and\s+)?(?:department|dept|school|faculty|division|chair|group|section|unit)\s+of\b|"
    r"(?:physics|applied\s+physics|theoretical\s+physics|quantum\s+physics|mathematics|"
    r"chemistry|computer\s+science|electrical\s+engineering|materials\s+science)\s+"
    r"(?:department|dept|division|school|group)\b)",
    re.I,
)
_NAMED_ORG_WORDS = frozenset({
    "university", "universite", "universitat", "universidad", "universita", "universiteit",
    "college", "institute", "institut", "instituto", "istituto", "academy", "academie",
    "laboratory", "laboratoire", "laboratorio", "center", "centre", "centro", "zentrum",
    "hospital", "polytechnic", "polytechnique", "observatory", "foundation", "corporation",
    "corp", "inc", "ltd", "limited", "gmbh", "company", "technologies", "systems", "solutions",
    "computing", "quantum", "research", "national", "federal", "state",
})
_UMBRELLA_ORG_RE = re.compile(
    r"^(?:the\s+)?(?:(?:state|city|national|technical|federal)\s+)?university\s+of\b|"
    r"\b(?:state\s+university|institute\s+of\s+technology|academy\s+of\s+sciences)\b|"
    r"^(?:max\s+planck|fraunhofer|helmholtz|leibniz)\s+institute\b",
    re.I,
)
_GENERIC_EMAIL_DOMAIN_STEMS = frozenset({"com", "org", "net", "edu", "gov", "ac", "co", "mail", "www"})


def _strip_emails(text: str | None) -> str:
    """Remove email addresses (and adjacent 'email:' labels) so PII never fragments keys or leaks to storage."""
    if not text:
        return ""
    if "@" not in text:
        return text
    cleaned = _EMAIL_RE.sub(" ", text)
    cleaned = _EMAIL_LABEL_RE.sub(" ", cleaned)
    return re.sub(r"\s+", " ", cleaned).strip(" ,;.-:()")


def is_pseudo_affiliation(text: str | None) -> bool:
    """True when an affiliation string is a journal-staff URL or bare URL rather than an institution."""
    if not text or not isinstance(text, str):
        return True
    s = text.strip()
    if not s:
        return True
    if _PSEUDO_JOURNAL_URL_RE.search(s):
        return True
    # Bare URL without any non-URL institutional text.
    if not _URL_RE.sub("", s).strip(" ,;.-:()[]"):
        return True
    return False


def _affil_content_tokens(text: str) -> frozenset[str]:
    norm = _expand_lab(normalized(text))
    return frozenset(
        tok for tok in norm.split()
        if tok not in _DEDUP_STOPWORDS and not any(ch.isdigit() for ch in tok)
    )


def deduplicate_affiliation_strings(strings: list[str]) -> list[str]:
    """Drop pseudo-affiliations and HAL-style duplicate reformattings while preserving distinct orgs.

    Two strings whose non-numeric content tokens have Jaccard >= 0.80 are collapsed to the richer
    (longer) string; distinct multi-institution strings remain intact.
    """
    cleaned: list[str] = []
    seen_norm: set[str] = set()
    for raw in strings:
        if not isinstance(raw, str) or is_pseudo_affiliation(raw):
            continue
        norm = normalized(raw)
        if not norm:
            # Retain institutional email-only strings (e.g. "alice@xanadu.ai") for the email-domain ROR tier,
            # while dropping generic webmail-only strings (e.g. "user@gmail.com").
            emails = _EMAIL_RE.findall(raw)
            doms = [d for em in emails if (d := ror_client.normalize_domain(em))]
            if not doms:
                continue
            norm = f"__email_domain__:{doms[0]}"
        if norm in seen_norm:
            continue
        seen_norm.add(norm)
        cleaned.append(raw.strip())
    if len(cleaned) <= 1:
        return cleaned

    kept: list[tuple[str, frozenset[str]]] = []
    for raw in cleaned:
        toks = _affil_content_tokens(raw)
        if not toks:
            if _EMAIL_RE.search(raw):
                kept.append((raw, frozenset()))
            continue
        merged = False
        for idx, (prev_raw, prev_toks) in enumerate(kept):
            if not prev_toks:
                continue
            union = toks | prev_toks
            if union and (len(toks & prev_toks) / len(union)) >= _HAL_DEDUP_JACCARD:
                if len(raw) > len(prev_raw):
                    kept[idx] = (raw, toks)
                merged = True
                break
        if not merged:
            kept.append((raw, toks))
    return [raw for raw, _ in kept]


def normalized(text: str | None) -> str:
    stripped = _strip_emails(text)
    folded = unicodedata.normalize("NFKD", stripped.translate(_EXTRA_ASCII))
    ascii_text = folded.encode("ascii", "ignore").decode().lower()
    return " ".join(re.findall(r"[a-z0-9]+", ascii_text))


def organization(text: str | None) -> str:
    """The organization part of an affiliation string: the text before the first comma, normalized."""
    return normalized((text or "").split(",")[0])


def organization_segments(text: str | None) -> list[str]:
    """Every unique normalized comma/semicolon-separated segment in order, with footnote prefixes stripped."""
    if not text:
        return []
    seen: set[str] = set()
    segments: list[str] = []
    for raw in re.split(r"[,;]", _strip_emails(text)):
        cleaned = _FOOTNOTE_PREFIX.sub("", raw).strip()
        norm = normalized(cleaned)
        if norm and norm not in seen:
            seen.add(norm)
            segments.append(norm)
    return segments


def alias_match_candidates(text: str | None) -> list[str]:
    """Ordered normalized candidates checked against `institution_aliases.json` (including joined corporate suffixes)."""
    if not text:
        return []
    segments = organization_segments(text)
    joined_corp = [
        f"{segments[i]} {segments[i + 1]}"
        for i in range(len(segments) - 1)
        if segments[i + 1] in _CORPORATE_SUFFIX_SEGMENTS
    ]
    seen: set[str] = set()
    out: list[str] = []
    for cand in [normalized(text), *joined_corp, *segments]:
        if cand and cand not in seen:
            seen.add(cand)
            out.append(cand)
    return out


def primary_org_segment(text: str | None) -> str:
    """Primary normalized organization segment, preserving corporate commas like 'Quantum Circuits, Inc.'."""
    segments = organization_segments(text)
    if len(segments) >= 2 and segments[1] in _CORPORATE_SUFFIX_SEGMENTS:
        return f"{segments[0]} {segments[1]}"
    if segments:
        return segments[0]
    return organization(text) or normalized(text)


def _expand_lab(norm_text: str) -> str:
    return _LAB_ABBREV.sub("laboratory", norm_text)


def load_institution_aliases(path: Path | None = None) -> dict[str, dict]:
    """Load curated normalized alias -> {ror, inst_id, name, ...} or {branches: [...]} mappings if the file exists."""
    target = path or Path(os.environ.get("INSTITUTION_ALIASES_PATH", str(_DEFAULT_ALIASES_PATH)))
    if not target.exists():
        return {}
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        logger.warning(f"Ignoring unreadable institution aliases file {target}: {e}")
        return {}
    entries = raw.get("aliases") if isinstance(raw, dict) and isinstance(raw.get("aliases"), dict) else raw
    if not isinstance(entries, dict):
        return {}
    out: dict[str, dict] = {}
    for k, v in entries.items():
        if not isinstance(k, str) or k.startswith("_") or not isinstance(v, dict):
            continue
        nk = normalized(k)
        if nk:
            out[nk] = v
    return out


def alias_targets(entry: dict) -> list[dict]:
    """The records an alias entry can resolve to: its `branches`, or the entry itself."""
    branches = entry.get("branches")
    if isinstance(branches, list):
        found = [branch for branch in branches if isinstance(branch, dict)]
        if found:
            return found
    return [entry]


def quarantine_exploded_affiliations(max_institutions: int = MAX_AFFILIATIONS_PER_AUTHOR_PAPER) -> int:
    """Flag (paper_id, author_id) rows with > `max_institutions` distinct OpenAlex institutions.

    Writes flagged pairs into `staging.anomalous_affiliations` so downstream credit calculations
    suppress the oversized affiliation list while preserving the author's paper credit.
    """
    with open_staging() as conn:
        conn.execute("DELETE FROM anomalous_affiliations")
        rows = conn.execute("""
            SELECT paper_id, author_id, COUNT(DISTINCT openalex_institution_id) AS n_inst
            FROM authorships
            WHERE openalex_institution_id IS NOT NULL
              AND paper_id NOT IN (SELECT paper_id FROM duplicate_papers)
            GROUP BY paper_id, author_id
            HAVING n_inst > ?
            ORDER BY n_inst DESC, paper_id, author_id
        """, (max_institutions,)).fetchall()
        if rows:
            conn.executemany(
                "INSERT OR REPLACE INTO anomalous_affiliations (paper_id, author_id, institution_count, reason) "
                "VALUES (?, ?, ?, ?)",
                [(pid, aid, n, f"oversized ({n} institutions > {max_institutions})") for pid, aid, n in rows],
            )
            for pid, aid, n in rows:
                logger.warning(f"    [Affiliation Guard] Quarantined ({pid}, {aid}): {n} distinct institutions")
    return len(rows)


def wilson_lower_bound(k: int, n: int, z: float = WILSON_Z) -> float:
    """Wilson score interval lower bound for binomial proportion k/n at confidence z."""
    if n <= 0 or k <= 0:
        return 0.0
    phat = min(max(k / float(n), 0.0), 1.0)
    z2 = z * z
    denom = 1.0 + z2 / n
    center = phat + z2 / (2.0 * n)
    rad = z * math.sqrt((phat * (1.0 - phat) + z2 / (4.0 * n)) / n)
    return max(0.0, (center - rad) / denom)


def known_strings(
    conn,
    key=normalized,
    min_uses: int = MIN_STRING_USES,
    wilson_min: float | None = None,
) -> dict[str, list[str]]:
    """key(string) -> canonical institutions meeting AGREEMENT and Wilson 95% lower bound (min_uses or more)."""
    uses = defaultdict(set)              # key -> (paper, author) occurrences
    by_inst = defaultdict(Counter)       # key -> canonical institution -> occurrences
    has_anomalies = bool(conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='anomalous_affiliations'"
    ).fetchone())
    anomaly_sql = (
        " AND NOT EXISTS (SELECT 1 FROM anomalous_affiliations an "
        "WHERE an.paper_id = a.paper_id AND an.author_id = a.author_id)"
        if has_anomalies else ""
    )
    for paper_id, author_id, string, inst in conn.execute(f"""
            SELECT a.paper_id, a.author_id, a.raw_affiliation_string,
                   COALESCE(i.canonical_inst_id, a.openalex_institution_id)
            FROM authorships a
            LEFT JOIN institutions i ON i.inst_id = a.openalex_institution_id
            WHERE a.openalex_institution_id IS NOT NULL AND a.raw_affiliation_string IS NOT NULL
              AND a.paper_id NOT IN (SELECT paper_id FROM duplicate_papers){anomaly_sql}"""):
        k = key(string)
        if k:
            uses[k].add((paper_id, author_id))
            by_inst[k][inst] += 1
    if wilson_min is None:
        eff_wilson = (
            WILSON_MIN_LOWER
            if min_uses >= MIN_STRING_USES
            else min(WILSON_MIN_LOWER, wilson_lower_bound(min_uses, min_uses) - 1e-6)
        )
    else:
        eff_wilson = float(wilson_min)
    out: dict[str, list[str]] = {}
    for k, occs in uses.items():
        total = len(occs)
        if total < min_uses:
            continue
        out[k] = sorted(
            inst
            for inst, cnt in by_inst[k].items()
            if cnt >= AGREEMENT * total and wilson_lower_bound(cnt, total) >= eff_wilson
        )
    return out


def _known_display_names(conn) -> dict[str, tuple[str, str | None]]:
    """Unique normalized staging institution display names (>=2 tokens or >=6 chars) -> (inst_id, location_code)."""
    by_norm: dict[str, list[tuple[str, str | None]]] = defaultdict(list)
    for inst_id, display_name, loc in conn.execute("""
            SELECT inst_id, display_name, location_code FROM institutions
            WHERE display_name IS NOT NULL AND (canonical_inst_id IS NULL OR canonical_inst_id = inst_id)"""):
        norm = normalized(display_name)
        if norm and (len(norm.split()) >= 2 or len(norm) >= 6):
            by_norm[norm].append((inst_id, loc))
    return {k: vals[0] for k, vals in by_norm.items() if len(vals) == 1}


def _ror_org_matches_string(org: dict, string: str) -> bool:
    """True when `org` is verified by `string` via whole phrase, token subset + org type, or confirmed acronym."""
    hint = detect_location_hint(string)
    ror_loc = ror_client.extract_ror_location(org)
    if hint and ror_loc and hint != ror_loc:
        return False

    norm_str = _expand_lab(normalized(string))
    if not norm_str:
        return False
    padded = f" {norm_str} "
    str_words = set(norm_str.split())

    names = ror_client.extract_ror_names(org)
    for raw_name, is_acronym in names:
        if not raw_name:
            continue
        if is_acronym:
            if (hint and ror_loc and hint == ror_loc
                    and re.fullmatch(r"[A-Z]{2,8}", raw_name)
                    and re.search(rf"\b{re.escape(raw_name)}\b", string)):
                return True
            continue
        norm_name = _expand_lab(normalized(raw_name))
        if not norm_name:
            continue
        if f" {norm_name} " in padded:
            return True
        nw = name_words(norm_name)
        if not nw:
            continue
        if (len(nw) >= 2 or (len(nw) == 1 and len(next(iter(nw))) >= 6)):
            if nw.issubset(str_words) and org_types_compatible(norm_name, norm_str):
                return True
    return False


def _choose_local_ror(records: list[dict], hint: str | None) -> str | None:
    """Pick a unique bare ROR id from local dump matches, preferring active records and confirming the location."""
    if not records:
        return None
    active = [r for r in records if (r.get("status") or "active").lower() == "active"]
    pool = active or records
    if hint:
        matching = [r for r in pool if ror_client.extract_ror_location(r) == hint]
        if len(matching) == 1:
            return ror_client.bare_ror_id(matching[0].get("id"))
        if matching:
            return None
        # Reject a single match whose location contradicts the string's location hint.
        non_conflicting = [r for r in pool if not ror_client.extract_ror_location(r)]
        if len(non_conflicting) == 1:
            return ror_client.bare_ror_id(non_conflicting[0].get("id"))
        return None
    if len(pool) == 1:
        return ror_client.bare_ror_id(pool[0].get("id"))
    return None


def _ror_choice_offline(string: str) -> str | None:
    """Look up `string` in the local indexed ROR v2 bulk dump (zero HTTP)."""
    if not ror_client.has_ror_dump():
        return None
    hint = detect_location_hint(string)
    candidates = organization_segments(string)
    full = normalized(string)
    if full and full not in candidates:
        candidates.append(full)
    # 1. Exact normalized non-acronym name lookup on each segment.
    for seg in candidates:
        if len(seg) < 4:
            continue
        for variant in (seg, _expand_lab(seg)):
            recs = ror_client.lookup_ror_by_name(variant, include_acronyms=False)
            rid = _choose_local_ror(recs, hint)
            if rid:
                return rid
    # 2. Location-confirmed uppercase acronyms (e.g. MIT, NIST, ETH, CNRS, IBM, RIKEN).
    if hint:
        for acr in _UPPER_ACRONYM.findall(string):
            recs = ror_client.lookup_ror_by_name(acr, include_acronyms=True)
            matching = [
                r for r in recs
                if (r.get("status") or "active").lower() == "active"
                and ror_client.extract_ror_location(r) == hint
            ]
            if len(matching) == 1:
                return ror_client.bare_ror_id(matching[0].get("id"))
    return None


def _ror_choice_api(string: str) -> str | None:
    """Query the live/cached ROR affiliation API and verify the chosen organization against `string`."""
    result = ror_client.match_affiliation(string)
    for item in (result or {}).get("items") or []:
        if not item.get("chosen"):
            continue
        org = item.get("organization") or {}
        if _ror_org_matches_string(org, string):
            return ror_client.bare_ror_id(org.get("id"))
    return None


def _email_domain_compatible(org: dict, email: str, string: str, norm_str: str) -> bool:
    """True when a ROR organization resolved from an email domain is consistent with the printed affiliation text."""
    if not norm_str or is_bare_department(string):
        return True
    str_words = set(norm_str.split())
    expanded_words = set(_expand_lab(norm_str).split())
    # 1. Domain label appears in the affiliation text or matches a segment initialism (e.g. crl.toshiba.co.uk -> CRL).
    dom = ror_client.normalize_domain(email) or ""
    seg_initialisms = {
        "".join(w[0] for w in seg.split() if w and w[0].isalpha())
        for seg in organization_segments(string)
        if len(seg.split()) >= 2
    }
    for label in dom.split(".")[:-1]:
        if len(label) >= 3 and label not in _GENERIC_EMAIL_DOMAIN_STEMS:
            if label in str_words or label in expanded_words or label in seg_initialisms:
                return True
    # 2. Any ROR name / acronym overlaps the printed text (with compatible org types).
    for raw_name, is_acr in ror_client.extract_ror_names(org):
        if not raw_name:
            continue
        if is_acr:
            norm_acr = normalized(raw_name)
            if len(norm_acr) >= 2 and norm_acr in str_words:
                return True
            continue
        nw = name_words(raw_name)
        if nw and (nw & expanded_words) and org_types_compatible(raw_name, norm_str):
            return True
    # 3. City confirmation when no corporate-vs-university mismatch exists (e.g. Cambridge Research Lab + crl.toshiba.co.uk).
    coords = ror_client.extract_ror_coords(org)
    if coords and coords[2]:
        norm_city = normalized(coords[2])
        if len(norm_city) >= 4 and f" {norm_city} " in f" {norm_str} ":
            org_types = {t.lower() for t in (org.get("types") or [])}
            has_corp = bool(str_words & _CORPORATE_SUFFIX_SEGMENTS)
            disp = _ror_display_name(org) or ""
            if not (has_corp and "education" in org_types) and (not disp or org_types_compatible(disp, norm_str)):
                return True
    return False


def _ror_choice_email_domain(string: str) -> str | None:
    """Offline CC0 ROR v2 email-domain lookup (strictly in-memory; never logs or persists email addresses)."""
    if "@" not in string:
        return None
    emails = _EMAIL_RE.findall(string)
    if not emails:
        return None
    hint = detect_location_hint(string)
    norm_str = normalized(string)
    for email in emails:
        recs = ror_client.lookup_ror_by_domain(email)
        rid = _choose_local_ror(recs, hint)
        if not rid:
            continue
        org = next((r for r in recs if ror_client.bare_ror_id(r.get("id")) == rid), None)
        if org and _email_domain_compatible(org, email, string, norm_str):
            return rid
    return None


def _ror_choice(string: str, *, use_apis: bool = True) -> str | None:
    """Return the verified bare ROR id for `string`, checking the offline dump first then ROR API if `use_apis`."""
    offline = _ror_choice_offline(string)
    if offline:
        return offline
    if not use_apis:
        return None
    return _ror_choice_api(string)


def _add_institution(conn, entity: dict) -> str:
    """Adds an OpenAlex institution to staging as OpenAlex returns it; returns its id."""
    inst_id = entity["id"].split("/")[-1]
    ror = ror_client.bare_ror_id(entity.get("ror"))
    location = entity.get("country_code")
    conn.execute("""
        INSERT OR IGNORE INTO institutions (inst_id, ror, openalex_id, display_name, location_code)
        VALUES (?, ?, ?, ?, ?)
    """, (inst_id, ror, inst_id, entity.get("display_name"), location))
    return inst_id


def _institution_for_ror(
    conn,
    ror: str,
    cache: dict,
    oa_client=None,
    *,
    use_apis: bool = True,
    allow_local_upsert: bool = False,
) -> str | None:
    """Staging's institution with this ROR id, or OpenAlex / local ROR dump fallback when permitted."""
    bare = ror_client.bare_ror_id(ror)
    if not bare:
        return None
    if bare in cache and (cache[bare] is not None or not allow_local_upsert):
        return cache[bare]
    row = conn.execute("SELECT inst_id FROM institutions WHERE ror = ? ORDER BY inst_id LIMIT 1",
                       (bare,)).fetchone()
    inst_id = row[0] if row else None
    if inst_id is None and use_apis:
        if oa_client is None:
            from pipeline.clients.openalex_client import OpenAlexClient
            oa_client = OpenAlexClient()
        entity = oa_client.get_entity(f"institutions/ror:{bare}")
        if entity and entity.get("id"):
            inst_id = _add_institution(conn, entity)
    if inst_id is None and allow_local_upsert:
        prof = ror_client.load_local_ror_profiles([bare]).get(bare)
        name = _ror_display_name(prof)
        if name:
            loc = ror_client.extract_ror_location(prof)
            inst_id = _upsert_curated_institution(
                conn, f"ROR_{bare}", ror=bare, display_name=name, location_code=loc
            )
    cache[bare] = inst_id
    return inst_id


def _upsert_curated_institution(
    conn,
    inst_id: str,
    *,
    ror: str | None = None,
    display_name: str,
    location_code: str | None = None,
) -> str:
    """Adds an institution named by an alias entry or found in the local ROR dump. `location_code` is ROR's when there
    is a ROR record; the others are placed from their printed affiliations (`locate_unregistered_institutions`)."""
    bare = ror_client.bare_ror_id(ror) if ror else None
    oa_id = inst_id if inst_id.startswith("I") else None
    loc = location_code.strip().upper() if isinstance(location_code, str) and location_code.strip() else None
    conn.execute("""
        INSERT OR IGNORE INTO institutions (inst_id, ror, openalex_id, display_name, location_code)
        VALUES (?, ?, ?, ?, ?)
    """, (inst_id, bare, oa_id, display_name, loc))
    return inst_id


def _ror_display_name(profile: dict | None) -> str | None:
    if not profile:
        return None
    for n in profile.get("names") or []:
        if "ror_display" in (n.get("types") or []) and n.get("value"):
            return n["value"]
    for n in profile.get("names") or []:
        if n.get("value"):
            return n["value"]
    return profile.get("name")


def _branch_location(conn, branch: dict) -> str | None:
    """The location code of a branch's record: ROR's for a ROR id, otherwise the staged institution's."""
    bare = ror_client.bare_ror_id(branch.get("ror")) if branch.get("ror") else None
    if bare:
        profile = ror_client.load_local_ror_profiles([bare]).get(bare)
        code = ror_client.extract_ror_location(profile) if profile else None
        if code:
            return code.upper()
        row = conn.execute(
            "SELECT location_code FROM institutions WHERE ror = ? AND location_code <> '' ORDER BY inst_id LIMIT 1", (bare,)
        ).fetchone()
        if row and row[0]:
            return row[0].upper()
    inst_id = branch.get("inst_id")
    if inst_id:
        row = conn.execute("SELECT location_code FROM institutions WHERE inst_id = ?", (inst_id,)).fetchone()
        if row and row[0]:
            return row[0].upper()
    return None


def _branch_city(branch: dict) -> str:
    """The normalized city of a branch's record: ROR's for a ROR id, otherwise the alias entry's own."""
    bare = ror_client.bare_ror_id(branch.get("ror")) if branch.get("ror") else None
    profile = ror_client.load_local_ror_profiles([bare]).get(bare) if bare else None
    coords = ror_client.extract_ror_coords(profile) if profile else None
    return normalized((coords[2] if coords and coords[2] else None) or branch.get("city") or "")


def _alias_branch(conn, entry: dict, string: str) -> dict:
    """The branch of an alias entry that a printed affiliation names: the one at the location the affiliation reads as,
    else the one whose city it prints, else the first."""
    branches = alias_targets(entry)
    if len(branches) == 1:
        return branches[0]
    hint = detect_location_hint(string)
    if hint:
        at_hint = [branch for branch in branches if _branch_location(conn, branch) == hint]
        if len(at_hint) == 1:
            return at_hint[0]
    padded = f" {normalized(string)} "
    in_city = [branch for branch in branches if len(city := _branch_city(branch)) >= 4 and f" {city} " in padded]
    if len(in_city) == 1:
        return in_city[0]
    return branches[0]


def _resolve_alias_entry(conn, entry: dict, string: str, ror_cache: dict, oa_client, use_apis: bool) -> str | None:
    target = _alias_branch(conn, entry, string)
    if target.get("ror"):
        bare = ror_client.bare_ror_id(target["ror"])
        inst = _institution_for_ror(conn, target["ror"], ror_cache, oa_client, use_apis=use_apis)
        if inst:
            return inst
        if bare:
            prof = ror_client.load_local_ror_profiles([bare]).get(bare)
            name = _ror_display_name(prof) or target.get("name")
            if name:
                curated_id = target.get("inst_id") or f"ROR_{bare}"
                loc = ror_client.extract_ror_location(prof) if prof else None
                _upsert_curated_institution(conn, curated_id, ror=bare, display_name=name, location_code=loc)
                ror_cache[bare] = curated_id
                return curated_id
    inst_id = target.get("inst_id")
    if inst_id:
        row = conn.execute("SELECT inst_id FROM institutions WHERE inst_id = ?", (inst_id,)).fetchone()
        if row:
            return row[0]
        if target.get("name"):
            return _upsert_curated_institution(conn, inst_id, ror=target.get("ror"), display_name=target["name"])
    return None


def _match_alias(conn, string: str, aliases: dict[str, dict], ror_cache: dict, oa_client, use_apis: bool) -> list[str]:
    if not aliases:
        return []
    for cand in alias_match_candidates(string):
        if cand in aliases:
            inst = _resolve_alias_entry(conn, aliases[cand], string, ror_cache, oa_client, use_apis)
            if inst:
                return [inst]
    return []


def _is_location_or_postal_segment(seg: str, location_hint: str | None = None) -> bool:
    if not seg:
        return True
    if location_hint and seg in location_names.subdivision_codes(location_hint):
        return True
    if re.fullmatch(r"\d{4,6}|[a-z]{1,3}\s+\d{4,6}(?:\s+\d{4})?", seg):
        return True
    if detect_location_hint(seg) is not None and not (set(seg.split()) & _NAMED_ORG_WORDS):
        return True
    return False


def is_bare_department(string: str | None) -> bool:
    """True when `string` names only a generic academic department/school without any named parent institution."""
    segs = organization_segments(string)
    if not segs:
        return False
    first = segs[0]
    if not _BARE_DEPT_SEG_RE.search(first):
        return False
    first_words = set(first.split())
    if first_words & (
        _NAMED_ORG_WORDS - {"quantum", "research", "national", "federal", "state", "laboratory", "center", "centre"}
    ):
        return False
    hint = detect_location_hint(string)
    for seg in segs[1:]:
        if _BARE_DEPT_SEG_RE.search(seg):
            if set(seg.split()) & (
                _NAMED_ORG_WORDS - {"quantum", "research", "national", "federal", "state", "laboratory", "center", "centre"}
            ):
                return False
            continue
        if _is_location_or_postal_segment(seg, hint):
            continue
        return False
    return True


def _match_paper_context(
    string: str,
    paper_insts: list[tuple[str, str, str | None]],
) -> list[str]:
    """Disambiguate bare departments or ambiguous multi-campus umbrellas using coauthors' matched institutions."""
    if not paper_insts:
        return []
    hint = detect_location_hint(string)

    # 1. Bare department (e.g. "Department of Physics"): assign only if coauthors on the paper
    #    unanimously point to a single compatible institution.
    if is_bare_department(string):
        compat = sorted({
            inst_id
            for inst_id, _disp, loc in paper_insts
            if not hint or not loc or loc == hint
        })
        return compat if len(compat) == 1 else []

    # 2. Ambiguous multi-campus umbrella (e.g. "University of Massachusetts", "University of California"):
    #    assign only when a unique coauthor institution on the paper refines that exact umbrella
    #    and no extra segment in `string` contradicts the candidate campus.
    segs = organization_segments(string)
    for idx, seg in enumerate(segs):
        if len(seg.split()) < 2 or not _UMBRELLA_ORG_RE.search(seg):
            continue
        seg_nw = name_words(seg)
        if not seg_nw:
            continue
        extra_segs = [
            s for j, s in enumerate(segs)
            if j != idx and not _BARE_DEPT_SEG_RE.search(s) and not _is_location_or_postal_segment(s, hint)
        ]
        matched_ids: set[str] = set()
        for inst_id, disp_name, loc in paper_insts:
            if not disp_name:
                continue
            if hint and loc and loc != hint:
                continue
            if not org_types_compatible(seg, disp_name):
                continue
            norm_disp = normalized(disp_name)
            if f" {seg} " not in f" {norm_disp} ":
                continue
            disp_words = set(norm_disp.split())
            contradicted = False
            for extra in extra_segs:
                extra_toks = [t for t in extra.split() if len(t) >= 3 and not t.isdigit() and t not in _DEDUP_STOPWORDS]
                if extra_toks and not all(t in disp_words for t in extra_toks):
                    contradicted = True
                    break
            if not contradicted:
                matched_ids.add(inst_id)
        if len(matched_ids) == 1:
            return [next(iter(matched_ids))]
    return []


def _match_org_segments(
    string: str,
    known_orgs: dict[str, list[str]],
    display_names: dict[str, tuple[str, str | None]],
) -> list[str]:
    # Segment 0 (standard organization prefix, plus footnote-stripped segment 0)
    first = organization(string)
    if first and known_orgs.get(first):
        return known_orgs[first]
    segments = organization_segments(string)
    if segments and known_orgs.get(segments[0]):
        return known_orgs[segments[0]]
    # Subsequent comma/semicolon segments require >=2 tokens to avoid matching 1-word cities or generic labels (e.g. "Quantum").
    for seg in segments[1:]:
        if len(seg.split()) >= 2 and known_orgs.get(seg):
            return known_orgs[seg]
    # Unique staging institution display names in any segment, guarded by the location hint.
    hint = detect_location_hint(string)
    for idx, seg in enumerate(segments):
        if idx > 0 and len(seg.split()) < 2:
            continue
        hit = display_names.get(seg)
        if hit:
            inst_id, loc = hit
            if hint and loc and hint != loc:
                continue
            return [inst_id]
    return []


def _resolve_string(
    conn,
    string: str,
    *,
    known: dict[str, list[str]],
    known_orgs: dict[str, list[str]],
    display_names: dict[str, tuple[str, str | None]],
    aliases: dict[str, dict],
    ror_cache: dict[str, str | None],
    oa_client,
    use_apis: bool,
    paper_insts: list[tuple[str, str, str | None]] | None = None,
) -> tuple[list[str], str]:
    if is_pseudo_affiliation(string):
        return [], "ignored"
    norm_s = normalized(string)
    if norm_s:
        insts = known.get(norm_s) or []
        if insts:
            return insts, "same string"
        insts = _match_alias(conn, string, aliases, ror_cache, oa_client, use_apis)
        if insts:
            return insts, "alias"
        insts = _match_org_segments(string, known_orgs, display_names)
        if insts:
            return insts, "same organization"
        ror = _ror_choice_offline(string)
        if ror:
            inst = _institution_for_ror(conn, ror, ror_cache, oa_client, use_apis=use_apis)
            if inst:
                return [inst], "ROR"
    ror_email = _ror_choice_email_domain(string)
    if ror_email:
        inst = _institution_for_ror(
            conn, ror_email, ror_cache, oa_client, use_apis=use_apis, allow_local_upsert=True
        )
        if inst:
            return [inst], "email domain ror"
    if use_apis and norm_s:
        ror = _ror_choice_api(string)
        if ror:
            inst = _institution_for_ror(conn, ror, ror_cache, oa_client, use_apis=True)
            if inst:
                return [inst], "ROR"
    if paper_insts and norm_s:
        insts = _match_paper_context(string, paper_insts)
        if insts:
            return insts, "paper context"
    return [], "ROR"


def _parse_json_strings(raw: str | None) -> list[str]:
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, list):
            return [s for s in parsed if isinstance(s, str)]
    except (TypeError, json.JSONDecodeError):
        pass
    return []


def _recover_secondary_affiliations(
    conn,
    *,
    known: dict[str, list[str]],
    known_orgs: dict[str, list[str]],
    display_names: dict[str, tuple[str, str | None]],
    aliases: dict[str, dict],
    ror_cache: dict[str, str | None],
) -> Counter:
    """Recover genuinely unmatched secondary affiliations on multi-affiliation rows using fast local tiers only."""
    conn.execute("DELETE FROM recovered_affiliations WHERE method LIKE 'secondary:%'")
    inst_meta = {
        inst_id: (canonical_id or inst_id, display_name or "")
        for inst_id, canonical_id, display_name in conn.execute(
            "SELECT inst_id, canonical_inst_id, display_name FROM institutions"
        )
    }
    rows = conn.execute("""
        SELECT a.paper_id, a.author_id, a.raw_affiliation_strings
        FROM authorships a
        WHERE a.openalex_institution_id IS NOT NULL
          AND a.raw_affiliation_strings IS NOT NULL
          AND a.paper_id NOT IN (SELECT paper_id FROM duplicate_papers)
          AND NOT EXISTS (
              SELECT 1 FROM anomalous_affiliations an
              WHERE an.paper_id = a.paper_id AND an.author_id = a.author_id
          )
        GROUP BY a.paper_id, a.author_id
        HAVING json_array_length(a.raw_affiliation_strings) > COUNT(DISTINCT a.openalex_institution_id)
        ORDER BY a.paper_id, a.author_id
    """).fetchall()
    counts: Counter = Counter()
    if not rows:
        return counts

    # Preload matched institution ids (respecting corrected_institution_id) and raw strings for candidates.
    candidates = {(pid, aid) for pid, aid, _ in rows}
    matched_insts: dict[tuple[str, str], set[str]] = defaultdict(set)
    matched_raws: dict[tuple[str, str], set[str]] = defaultdict(set)
    for pid, aid, inst_id, raw_str in conn.execute("""
        SELECT paper_id, author_id, COALESCE(corrected_institution_id, openalex_institution_id), raw_affiliation_string
        FROM authorships
        WHERE COALESCE(corrected_institution_id, openalex_institution_id) IS NOT NULL
    """):
        key = (pid, aid)
        if key in candidates:
            matched_insts[key].add(inst_id)
            if raw_str:
                matched_raws[key].add(normalized(raw_str))

    for paper_id, author_id, strings_json in rows:
        key = (paper_id, author_id)
        existing_ids = matched_insts[key]
        existing_canon = {inst_meta.get(i, (i, ""))[0] for i in existing_ids}
        existing_word_sets = [
            nw for i in existing_ids | existing_canon
            if (nw := name_words(inst_meta.get(i, (i, ""))[1]))
        ]
        existing_raws = matched_raws[key]

        raw_list = deduplicate_affiliation_strings(_parse_json_strings(strings_json))
        if not raw_list:
            continue

        row_added = False
        for string in raw_list:
            norm_s = normalized(string)
            if not norm_s or norm_s in existing_raws:
                continue
            str_words = set(_expand_lab(norm_s).split())
            if any(mw.issubset(str_words) for mw in existing_word_sets):
                continue
            insts, method = _resolve_string(
                conn,
                string,
                known=known,
                known_orgs=known_orgs,
                display_names=display_names,
                aliases=aliases,
                ror_cache=ror_cache,
                oa_client=None,
                use_apis=False,
            )
            added_here = False
            for inst in insts:
                canon = inst_meta.get(inst, (inst, ""))[0]
                if inst in existing_ids or canon in existing_canon:
                    continue
                conn.execute(
                    "INSERT OR IGNORE INTO recovered_affiliations VALUES (?, ?, ?, ?, ?)",
                    (paper_id, author_id, inst, _strip_emails(string), f"secondary: {method}"),
                )
                existing_ids.add(inst)
                existing_canon.add(canon)
                added_here = True
                row_added = True
            if added_here:
                counts[f"secondary: {method}"] += 1
        if row_added:
            counts["secondary rows recovered"] += 1
    return counts


def recover_secondary_affiliations(*, aliases_path: Path | None = None) -> dict[str, int]:
    """Post-consolidation pass recovering missed secondary affiliations after canonical_inst_id is populated."""
    aliases = load_institution_aliases(aliases_path)
    with open_staging() as conn:
        known = known_strings(conn)
        known_orgs = known_strings(conn, key=organization, min_uses=MIN_ORGANIZATION_USES)
        display_names = _known_display_names(conn)
        counts = _recover_secondary_affiliations(
            conn,
            known=known,
            known_orgs=known_orgs,
            display_names=display_names,
            aliases=aliases,
            ror_cache={},
        )
    logger.info(f"  ✓  Secondary affiliations recovered for {counts['secondary rows recovered']:,} author row(s)")
    return dict(counts)


def locate_unregistered_institutions(conn=None) -> int:
    """Give each institution that no source places the location its printed affiliations name.

    An institution with neither a ROR id nor an OpenAlex id (a curated alias entry), or one no source gave a location
    code, takes the code that a strict majority of the printed affiliations attributed to it name: the strings OpenAlex
    matched to it, the strings recovered for it, and the single-string rows a correction moved to it. Strings that name
    no location don't count, and without a strict majority the code is left empty. The reset before every merge run
    restores the codes the sources gave (pipeline/stages/reset.py), so every run decides these afresh. Returns how many
    institutions changed.
    """
    owns_conn = conn is None
    ctx = open_staging() if owns_conn else None
    db = ctx.__enter__() if ctx is not None else conn
    try:
        targets = dict(db.execute("""
            SELECT inst_id, NULLIF(TRIM(COALESCE(location_code, '')), '') FROM institutions
            WHERE ((ror IS NULL OR ror = '') AND openalex_id IS NULL) OR location_code IS NULL OR TRIM(location_code) = ''
        """).fetchall())
        if not targets:
            return 0
        votes: dict[str, Counter] = defaultdict(Counter)

        def vote(inst_id: str | None, string: str | None) -> None:
            if inst_id in targets and string:
                hint = detect_location_hint(string)
                if hint:
                    votes[inst_id][hint] += 1

        for inst_id, string in db.execute(
            "SELECT openalex_institution_id, raw_affiliation_string FROM authorships WHERE openalex_institution_id IS NOT NULL"
        ):
            vote(inst_id, string)
        for inst_id, string in db.execute("SELECT inst_id, raw_string FROM recovered_affiliations"):
            vote(inst_id, string)
        for inst_id, raw_json in db.execute(
            "SELECT corrected_institution_id, raw_affiliation_strings FROM authorships WHERE corrected_institution_id IS NOT NULL"
        ):
            if inst_id in targets:
                strings = deduplicate_affiliation_strings(_parse_json_strings(raw_json))
                if len(strings) == 1:
                    vote(inst_id, strings[0])

        changed: list[tuple[str | None, str]] = []
        for inst_id, current in targets.items():
            counts = votes.get(inst_id)
            code = None
            if counts:
                lead, n = counts.most_common(1)[0]
                if 2 * n > sum(counts.values()):
                    code = lead
            if code != current:
                changed.append((code, inst_id))
        if changed:
            db.executemany("UPDATE institutions SET location_code = ? WHERE inst_id = ?", changed)
        return len(changed)
    finally:
        if ctx is not None:
            ctx.__exit__(None, None, None)


def recover_affiliations(
    use_apis: bool = True,
    *,
    aliases_path: Path | None = None,
    include_secondary: bool = False,
) -> dict[str, int]:
    """Fills staging.recovered_affiliations for unmatched and quarantined oversized-affiliation rows. Returns counts by method."""
    oa_client = None
    if use_apis:
        from pipeline.clients.openalex_client import OpenAlexClient
        oa_client = OpenAlexClient()
    aliases = load_institution_aliases(aliases_path)
    with open_staging() as conn:
        conn.execute("DELETE FROM recovered_affiliations")
        known = known_strings(conn)
        known_orgs = known_strings(conn, key=organization, min_uses=MIN_ORGANIZATION_USES)
        display_names = _known_display_names(conn)

        auth_cols = {r[1] for r in conn.execute("PRAGMA table_info(authorships)")}
        clean_col = "clean_affiliation_strings" if "clean_affiliation_strings" in auth_cols else "NULL"
        clean_ror_col = "clean_affiliation_rors" if "clean_affiliation_rors" in auth_cols else "NULL"
        has_anomalies = bool(conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='anomalous_affiliations'"
        ).fetchone())

        null_rows = conn.execute(f"""
            SELECT paper_id, author_id, {clean_col}, raw_affiliation_strings, {clean_ror_col}
            FROM authorships
            WHERE openalex_institution_id IS NULL
              AND COALESCE({clean_ror_col}, {clean_col}, raw_affiliation_strings) IS NOT NULL
              AND paper_id NOT IN (SELECT paper_id FROM duplicate_papers)
            ORDER BY paper_id, author_id""").fetchall()

        anomalous_rows = conn.execute(f"""
            SELECT a.paper_id, a.author_id, MAX({clean_col}), MAX(a.raw_affiliation_strings), MAX({clean_ror_col})
            FROM authorships a
            JOIN anomalous_affiliations an
              ON an.paper_id = a.paper_id AND an.author_id = a.author_id
            WHERE COALESCE({clean_ror_col}, {clean_col}, a.raw_affiliation_strings) IS NOT NULL
              AND a.paper_id NOT IN (SELECT paper_id FROM duplicate_papers)
            GROUP BY a.paper_id, a.author_id
            ORDER BY a.paper_id, a.author_id""").fetchall() if has_anomalies else []

        # Preload coauthors' matched institutions on candidate papers for paper-context disambiguation.
        paper_insts_map: dict[str, list[tuple[str, str, str | None]]] = defaultdict(list)
        needed_pids = sorted({pid for pid, *_ in null_rows} | {pid for pid, *_ in anomalous_rows})
        if needed_pids:
            anom_sql = (
                " AND NOT EXISTS (SELECT 1 FROM anomalous_affiliations an "
                "WHERE an.paper_id = a.paper_id AND an.author_id = a.author_id)"
                if has_anomalies else ""
            )
            seen_pi: set[tuple[str, str]] = set()
            for i in range(0, len(needed_pids), 500):
                chunk = needed_pids[i:i + 500]
                marks = ",".join("?" * len(chunk))
                for pid, iid, disp, loc in conn.execute(f"""
                    SELECT DISTINCT a.paper_id,
                           COALESCE(i.canonical_inst_id, a.corrected_institution_id, a.openalex_institution_id) AS cid,
                           COALESCE(ic.display_name, i.display_name) AS dname,
                           COALESCE(ic.location_code, i.location_code) AS loc
                    FROM authorships a
                    JOIN institutions i ON i.inst_id = COALESCE(a.corrected_institution_id, a.openalex_institution_id)
                    LEFT JOIN institutions ic ON ic.inst_id = i.canonical_inst_id
                    WHERE a.paper_id IN ({marks})
                      AND COALESCE(a.corrected_institution_id, a.openalex_institution_id) IS NOT NULL{anom_sql}
                """, chunk):
                    if iid and (pid, iid) not in seen_pi:
                        seen_pi.add((pid, iid))
                        paper_insts_map[pid].append((iid, disp or "", loc))

        inst_names_cache: dict[str, str] = {
            iid: disp or ""
            for iid, disp in conn.execute("SELECT inst_id, display_name FROM institutions")
        }
        ror_cache: dict[str, str | None] = {}
        counts: Counter = Counter()

        def _process_pair(
            paper_id: str,
            author_id: str,
            clean_json: str | None,
            raw_json: str | None,
            clean_rors_json: str | None,
            *,
            is_anomaly: bool,
        ) -> None:
            preferred = deduplicate_affiliation_strings(_parse_json_strings(clean_json))
            fallback = deduplicate_affiliation_strings(_parse_json_strings(raw_json))
            strings = preferred if preferred else fallback
            clean_rors = list(dict.fromkeys(
                bare for raw_r in _parse_json_strings(clean_rors_json)
                if (bare := ror_client.bare_ror_id(raw_r))
            ))
            if not strings and not clean_rors:
                if not is_anomaly:
                    counts["rows not recovered"] += 1
                return
            # Do not reintroduce an oversized list when only an oversized raw list is available for a quarantined row.
            if is_anomaly and not clean_rors and not preferred and len(strings) > MAX_AFFILIATIONS_PER_AUTHOR_PAPER:
                counts["anomalous rows not recovered"] += 1
                return

            resolved_entries: list[tuple[str, str, str]] = []
            distinct_insts: set[str] = set()

            # Direct CC0 Crossref ROR tier: map bare ROR IDs directly before string heuristics.
            if clean_rors and (not is_anomaly or len(clean_rors) <= MAX_AFFILIATIONS_PER_AUTHOR_PAPER):
                default_label = _strip_emails(strings[0]) if len(strings) == 1 else ""
                for bare in clean_rors:
                    inst = _institution_for_ror(
                        conn, bare, ror_cache, oa_client, use_apis=use_apis, allow_local_upsert=True
                    )
                    if inst and inst not in distinct_insts:
                        resolved_entries.append((inst, default_label, "crossref ror"))
                        distinct_insts.add(inst)
                        if inst not in inst_names_cache:
                            row = conn.execute("SELECT display_name FROM institutions WHERE inst_id = ?", (inst,)).fetchone()
                            inst_names_cache[inst] = (row[0] or "") if row else ""

            need_string_pass = bool(strings) and (not resolved_entries or len(strings) > len(distinct_insts))
            if need_string_pass:
                existing_word_sets = [
                    nw for iid in distinct_insts
                    if (nw := name_words(inst_names_cache.get(iid, "")))
                ]
                paper_insts = paper_insts_map.get(paper_id)
                for string in strings:
                    if existing_word_sets:
                        str_words = set(_expand_lab(normalized(string)).split())
                        if str_words and any(mw.issubset(str_words) for mw in existing_word_sets):
                            continue
                    insts, method = _resolve_string(
                        conn,
                        string,
                        known=known,
                        known_orgs=known_orgs,
                        display_names=display_names,
                        aliases=aliases,
                        ror_cache=ror_cache,
                        oa_client=oa_client,
                        use_apis=use_apis,
                        paper_insts=paper_insts,
                    )
                    for inst in insts:
                        if inst not in distinct_insts:
                            resolved_entries.append((inst, _strip_emails(string), method))
                            distinct_insts.add(inst)

            if is_anomaly and len(distinct_insts) > MAX_AFFILIATIONS_PER_AUTHOR_PAPER:
                counts["anomalous rows not recovered"] += 1
                return

            found = False
            methods_hit: Counter = Counter()
            for inst, raw_label, method in resolved_entries:
                label = f"anomaly: {method}" if is_anomaly else method
                conn.execute(
                    "INSERT OR IGNORE INTO recovered_affiliations VALUES (?, ?, ?, ?, ?)",
                    (paper_id, author_id, inst, raw_label, label),
                )
                found = True
                methods_hit[(raw_label or inst, method)] += 1
            for (_s, method) in methods_hit:
                counts[method] += 1
            if is_anomaly:
                counts["anomalous rows recovered" if found else "anomalous rows not recovered"] += 1
            else:
                counts["rows recovered" if found else "rows not recovered"] += 1

        for paper_id, author_id, clean_json, raw_json, clean_rors_json in null_rows:
            _process_pair(paper_id, author_id, clean_json, raw_json, clean_rors_json, is_anomaly=False)

        for paper_id, author_id, clean_json, raw_json, clean_rors_json in anomalous_rows:
            _process_pair(paper_id, author_id, clean_json, raw_json, clean_rors_json, is_anomaly=True)

        if include_secondary:
            sec_counts = _recover_secondary_affiliations(
                conn,
                known=known,
                known_orgs=known_orgs,
                display_names=display_names,
                aliases=aliases,
                ror_cache=ror_cache,
            )
            counts.update(sec_counts)

    logger.info(
        f"  ✓  Affiliations recovered for {counts['rows recovered']:,} of {len(null_rows):,} author rows with no "
        f"institution (strings: {counts['crossref ror']:,} crossref ROR, {counts['same string']:,} same string, "
        f"{counts['alias']:,} alias, {counts['same organization']:,} same organization, {counts['ROR']:,} ROR, "
        f"{counts['email domain ror']:,} email domain ROR, {counts['paper context']:,} paper context; "
        f"quarantined oversized rows recovered: {counts['anomalous rows recovered']:,}/{len(anomalous_rows):,})"
    )
    return dict(counts)
