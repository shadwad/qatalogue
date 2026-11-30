import json
import logging
import re
import unicodedata
from collections import defaultdict
from pathlib import Path

from pipeline.clients import ror_client
from pipeline.clients.ror_client import bare_ror_id, extract_ror_names, load_local_ror_profiles
from pipeline.core.audit import _audit
from pipeline.core.institutions import (
    detect_all_location_hints,
    detect_location_hint,
    is_subset_name,
    name_words,
    org_types_compatible,
)
from pipeline.db.connection import open_staging
from pipeline.stages.affiliations import (
    MIN_ORGANIZATION_USES,
    _expand_lab,
    _institution_for_ror,
    _resolve_alias_entry,
    alias_match_candidates,
    alias_targets,
    deduplicate_affiliation_strings,
    known_strings,
    load_institution_aliases,
    normalized,
    organization,
    organization_segments,
)
from pipeline.stages.ror_gravity import haversine

logger = logging.getLogger(__name__)

SAME_PLACE_KM = 1.0  # two institutions closer than this are at one place, whatever location codes they carry

_SHELL_PUNCT_SPACE = str.maketrans({"’": " ", "‘": " ", "–": " ", "—": " ", "-": " ", "/": " ", "'": " "})
_INDEPENDENT_EDU_RE = re.compile(r"\b(?:university|universite|universitat|universita|universidad|ecole|college|school|polytechnique|centralesupelec)\b")
_GENERIC_ADMIN_SHELL_RE = re.compile(
    r"^(?:department of |faculty of |division of |centro cientifico tecnologico\b|"
    r"institut national de physique nucleaire et de physique des particules$|"
    r"institut national de physique$|"
    r"institut national des sciences de l univers$|"
    r"institut des sciences de l ingenierie et des systemes$)",
    re.I,
)
_UNIV_PARENT_RE = re.compile(r"\b(?:university|universite|universitat|universita|universidad)\b")
_INTL_JOINT_UNIT_RE = re.compile(
    r"\b(?:international\s+joint|international\s+campus|"
    r"international\s+research\s+(?:laboratory|lab|unit|center|centre)|"
    r"joint\s+(?:research\s+)?(?:unit|lab(?:oratory)?|center|centre|school|institute)|"
    r"umi\s*\d+|irl\s*\d+|majulab|jfli|cintra|limms|etsf|"
    r"european\s+theoretical\s+spectroscopy\s+facility|french\s+american\s+center)\b",
    re.I,
)
_LOCATION_PAREN_RE = re.compile(r"\s*\([^()]+\)\s*$")
_GENERIC_UNIT_NAME_RE = re.compile(
    r"^(?:department|dept|school|faculty|division|institute|institut|center|centre|laboratory|lab)\s+"
    r"(?:of|for|fur|de|di)\s+"
    r"(?:theoretical\s+physics|physics|applied\s+physics|quantum\s+physics|experimental\s+physics|"
    r"mathematics|chemistry|computer\s+science|electrical\s+engineering|materials\s+science)\b",
    re.I,
)
_UPPER_ACR_RE = re.compile(r"\b[A-Z]{2,8}\b")


def _shell_norm(text: str | None) -> str:
    folded = unicodedata.normalize("NFKD", (text or "").translate(_SHELL_PUNCT_SPACE))
    ascii_text = folded.encode("ascii", "ignore").decode().lower()
    return " ".join(re.findall(r"[a-z0-9]+", ascii_text))


def _strip_location_paren(name: str | None) -> str:
    return _LOCATION_PAREN_RE.sub("", (name or "").strip()).strip()


def _alias_places(aliases: dict[str, dict]) -> dict[str, tuple[float, float]]:
    """inst_id -> (lat, lng) for the alias entries (and their branches) that give coordinates."""
    places: dict[str, tuple[float, float]] = {}
    for entry in aliases.values():
        for target in alias_targets(entry):
            inst_id, lat, lng = target.get("inst_id"), target.get("lat"), target.get("lng")
            if isinstance(inst_id, str) and lat is not None and lng is not None:
                try:
                    places.setdefault(inst_id, (float(lat), float(lng)))
                except (TypeError, ValueError):
                    pass
    return places


def _ror_choice_offline_for_location(string: str, location: str) -> str | None:
    """Offline ROR lookup strictly constrained to active records in `location` (zero HTTP)."""
    if not ror_client.has_ror_dump():
        return None
    target_loc = location.upper()
    candidates = organization_segments(string)
    full = normalized(string)
    if full and full not in candidates:
        candidates.append(full)
    for seg in candidates:
        if len(seg) < 4:
            continue
        for variant in (seg, _expand_lab(seg)):
            recs = ror_client.lookup_ror_by_name(variant, include_acronyms=False)
            matching = [
                r for r in recs
                if (r.get("status") or "active").lower() == "active"
                and (ror_client.extract_ror_location(r) or "").upper() == target_loc
            ]
            if len(matching) == 1:
                return bare_ror_id(matching[0].get("id"))
    for acr in _UPPER_ACR_RE.findall(string):
        recs = ror_client.lookup_ror_by_name(acr, include_acronyms=True)
        matching = [
            r for r in recs
            if (r.get("status") or "active").lower() == "active"
            and (ror_client.extract_ror_location(r) or "").upper() == target_loc
        ]
        if len(matching) == 1:
            return bare_ror_id(matching[0].get("id"))
    return None


def fix_location_contradictions(
    *,
    aliases_path: Path | None = None,
    conn=None,
    audit: bool = True,
) -> list[tuple[str, str, str, str]]:
    """Conservatively correct non-NULL OpenAlex institution rows whose location contradicts the printed affiliation.

    Operates on single-affiliation (after HAL deduplication) rows whose printed string mentions
    exactly one ISO-2 location ``hint`` different from the assigned institution's ``location_code``,
    while skipping:
      * compound strings naming several locations (``len(detect_all_location_hints(raw)) > 1``),
      * international joint labs / campuses (MajuLab, CINTRA, JFLI, LIMMS, ETSF, UMI/IRL, etc.),
      * rows where the assigned institution's distinctive city or independent name appears alongside
        a distinct host institution (only rewrites same-brand twins at different locations, ROR parent/child branches,
        or misattributed generic/unprinted foreign institutions),
      * moves to an institution with no known location (ROR's, or the alias file's), or to one less than
        SAME_PLACE_KM from the assigned institution: two records at one place keep the assignment they have.

    Returns ``(paper_id, author_id, old_inst_id, target_inst_id)`` tuples for ``apply_paper_local_merges()``.
    """
    aliases = load_institution_aliases(aliases_path)
    alias_places = _alias_places(aliases)
    owns_conn = conn is None
    ctx = open_staging() if owns_conn else None
    db = ctx.__enter__() if ctx is not None else conn
    try:
        has_anomalies = bool(db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='anomalous_affiliations'"
        ).fetchone())
        anom_sql = (
            " AND NOT EXISTS (SELECT 1 FROM anomalous_affiliations an "
            "WHERE an.paper_id = a.paper_id AND an.author_id = a.author_id)"
            if has_anomalies else ""
        )

        # Preload institution metadata and location-scoped unique display/base-brand lookup maps.
        inst_meta: dict[str, tuple[str, str, str, str | None]] = {}
        name_by_loc: dict[tuple[str, str], list[str]] = defaultdict(list)
        brand_by_loc: dict[tuple[str, str], list[str]] = defaultdict(list)
        for inst_id, canon_id, disp_name, loc_code, raw_ror in db.execute(
            "SELECT inst_id, COALESCE(canonical_inst_id, inst_id), display_name, location_code, ror FROM institutions"
        ):
            loc_u = (loc_code or "").strip().upper()
            bare = bare_ror_id(raw_ror)
            inst_meta[inst_id] = (canon_id or inst_id, disp_name or "", loc_u, bare)
            if loc_u and disp_name and (canon_id is None or canon_id == inst_id):
                nd = normalized(disp_name)
                if nd and (len(nd.split()) >= 2 or len(nd) >= 6):
                    name_by_loc[(nd, loc_u)].append(inst_id)
                base_nd = normalized(_strip_location_paren(disp_name))
                if base_nd and base_nd != nd and (len(base_nd.split()) >= 2 or len(base_nd) >= 6):
                    brand_by_loc[(base_nd, loc_u)].append(inst_id)

        unique_name_by_loc = {k: v[0] for k, v in name_by_loc.items() if len(v) == 1}
        unique_brand_by_loc = {k: v[0] for k, v in brand_by_loc.items() if len(v) == 1}
        known_orgs = known_strings(db, key=organization, min_uses=MIN_ORGANIZATION_USES)

        rows = db.execute(f"""
            SELECT a.paper_id, a.author_id,
                   COALESCE(a.corrected_institution_id, a.openalex_institution_id) AS cur_inst,
                   COALESCE(i.canonical_inst_id, a.corrected_institution_id, a.openalex_institution_id) AS canon_inst,
                   COALESCE(ic.display_name, i.display_name) AS display_name,
                   UPPER(COALESCE(ic.location_code, i.location_code, '')) AS loc,
                   COALESCE(ic.ror, i.ror) AS ror,
                   a.raw_affiliation_strings
            FROM authorships a
            JOIN institutions i ON i.inst_id = COALESCE(a.corrected_institution_id, a.openalex_institution_id)
            LEFT JOIN institutions ic ON ic.inst_id = i.canonical_inst_id
            WHERE COALESCE(a.corrected_institution_id, a.openalex_institution_id) IS NOT NULL
              AND a.raw_affiliation_strings IS NOT NULL
              AND a.raw_affiliation_strings <> '[]'
              AND a.paper_id NOT IN (SELECT paper_id FROM duplicate_papers){anom_sql}
            ORDER BY a.paper_id, a.author_id, cur_inst
        """).fetchall()

        # Group by (paper_id, author_id) and cache parsed/deduplicated raw string.
        by_pair: dict[tuple[str, str], list[tuple[str, str, str, str, str | None]]] = defaultdict(list)
        raw_by_pair: dict[tuple[str, str], str] = {}
        skip_pair: set[tuple[str, str]] = set()
        for pid, aid, cur_inst, canon_inst, disp_name, loc, raw_ror, rjson in rows:
            key = (pid, aid)
            if key in skip_pair:
                continue
            if key not in raw_by_pair:
                try:
                    parsed = json.loads(rjson)
                except (TypeError, json.JSONDecodeError):
                    skip_pair.add(key)
                    continue
                if not isinstance(parsed, list):
                    skip_pair.add(key)
                    continue
                deduped = deduplicate_affiliation_strings([s for s in parsed if isinstance(s, str)])
                if len(deduped) != 1:
                    skip_pair.add(key)
                    continue
                raw_by_pair[key] = deduped[0]
            by_pair[key].append((cur_inst, canon_inst, disp_name or "", loc, bare_ror_id(raw_ror)))

        # First pass: collect candidate contradictions and batch-load local ROR profiles only for involved RORs.
        prelim: list[tuple[str, str, str, str, str, str, str | None, str, str]] = []
        needed_rors: set[str] = set()
        hint_cache: dict[str, tuple[str | None, set[str], bool]] = {}
        for key, entries in by_pair.items():
            raw = raw_by_pair[key]
            cached = hint_cache.get(raw)
            if cached is None:
                hint = detect_location_hint(raw)
                if not hint or _INTL_JOINT_UNIT_RE.search(raw):
                    cached = (None, set(), True)
                else:
                    all_h = detect_all_location_hints(raw)
                    cached = (hint, all_h, len(all_h) > 1)
                hint_cache[raw] = cached
            hint, all_h, skip_str = cached
            if skip_str or not hint:
                continue
            pid, aid = key
            for cur_inst, canon_inst, disp_name, loc, cur_ror in entries:
                if not loc or loc == hint or loc in all_h:
                    continue
                prelim.append((pid, aid, cur_inst, canon_inst, disp_name, loc, cur_ror, raw, hint))
                if cur_ror:
                    needed_rors.add(cur_ror)

        if not prelim:
            return []

        ror_profiles = load_local_ror_profiles(needed_rors) if needed_rors else {}
        ror_cache: dict[str, str | None] = {}
        resolve_cache: dict[tuple[str, str], tuple[str | None, str]] = {}

        def _inst_info(inst_id: str) -> tuple[str, str, str, str | None]:
            info = inst_meta.get(inst_id)
            if info is not None:
                return info
            row = db.execute(
                "SELECT COALESCE(canonical_inst_id, inst_id), display_name, location_code, ror "
                "FROM institutions WHERE inst_id = ?",
                (inst_id,),
            ).fetchone()
            if not row:
                return (inst_id, "", "", None)
            info = (row[0] or inst_id, row[1] or "", (row[2] or "").strip().upper(), bare_ror_id(row[3]))
            inst_meta[inst_id] = info
            return info

        def _resolve_in_location(raw_str: str, target_loc: str) -> tuple[str | None, str]:
            ck = (raw_str, target_loc)
            if ck in resolve_cache:
                return resolve_cache[ck]
            found: tuple[str | None, str] = (None, "")

            # 1. Curated alias constrained to target_loc.
            if aliases:
                for cand in alias_match_candidates(raw_str):
                    if cand in aliases:
                        inst = _resolve_alias_entry(db, aliases[cand], raw_str, ror_cache, None, False)
                        if inst and _inst_info(inst)[2] == target_loc:
                            found = (inst, "alias")
                            break

            # 2. Offline ROR dump strictly constrained to target_loc.
            if not found[0]:
                rid = _ror_choice_offline_for_location(raw_str, target_loc)
                if rid:
                    inst = _institution_for_ror(
                        db, rid, ror_cache, None, use_apis=False, allow_local_upsert=True
                    )
                    if inst and _inst_info(inst)[2] == target_loc:
                        found = (inst, "ror")

            # 3. Location-unique staging display name or stripped-brand name across segments.
            if not found[0]:
                segs = organization_segments(raw_str)
                for idx, seg in enumerate(segs):
                    if idx > 0 and len(seg.split()) < 2:
                        continue
                    inst = unique_name_by_loc.get((seg, target_loc)) or unique_brand_by_loc.get((seg, target_loc))
                    if inst:
                        found = (inst, "display-name")
                        break

            # 4. Staging known_orgs whose unique resolved institution is in target_loc.
            if not found[0]:
                segs = organization_segments(raw_str)
                for idx, seg in enumerate(segs):
                    if idx > 0 and len(seg.split()) < 2:
                        continue
                    cand_insts = known_orgs.get(seg) or []
                    if len(cand_insts) == 1 and _inst_info(cand_insts[0])[2] == target_loc:
                        found = (cand_insts[0], "known-org")
                        break

            resolve_cache[ck] = found
            return found

        def _is_related_ror(r1: str | None, r2: str | None) -> bool:
            if not r1 or not r2 or r1 == r2:
                return False
            for src, dst in ((r1, r2), (r2, r1)):
                prof = ror_profiles.get(src)
                if prof:
                    for rel in prof.get("relationships") or []:
                        if bare_ror_id(rel.get("id")) == dst:
                            return True
            return False

        corrections: list[tuple[str, str, str, str]] = []
        seen_corr: set[tuple[str, str, str]] = set()
        for pid, aid, cur_inst, canon_inst, cur_name, cur_loc, cur_ror, raw, hint in prelim:
            target_inst, method = _resolve_in_location(raw, hint)
            if not target_inst or target_inst == cur_inst:
                continue
            tgt_canon, tgt_name, tgt_loc, tgt_ror = _inst_info(target_inst)
            if tgt_loc != hint or tgt_canon == canon_inst:
                continue

            # Reject if cur_inst's distinctive city (different from target's city) is literally printed in `raw`.
            cur_prof = ror_profiles.get(cur_ror) if cur_ror else None
            tgt_prof = ror_profiles.get(tgt_ror) if tgt_ror else None
            if tgt_ror and tgt_prof is None:
                loaded = load_local_ror_profiles([tgt_ror])
                ror_profiles.update(loaded)
                tgt_prof = ror_profiles.get(tgt_ror)
            cur_coords = ror_client.extract_ror_coords(cur_prof)
            tgt_coords = ror_client.extract_ror_coords(tgt_prof)
            cur_at = cur_coords[:2] if cur_coords else alias_places.get(cur_inst)
            tgt_at = tgt_coords[:2] if tgt_coords else alias_places.get(target_inst)
            if tgt_at is None or (cur_at is not None and haversine(*cur_at, *tgt_at) < SAME_PLACE_KM):
                continue
            cur_city = normalized(cur_coords[2]) if cur_coords and cur_coords[2] else ""
            tgt_city = normalized(tgt_coords[2]) if tgt_coords and tgt_coords[2] else ""
            norm_raw = normalized(raw)
            if len(cur_city) >= 5 and cur_city != tgt_city and f" {cur_city} " in f" {norm_raw} ":
                continue

            cur_base = _strip_location_paren(cur_name)
            tgt_base = _strip_location_paren(tgt_name)
            cur_nw = name_words(cur_base)
            tgt_nw = name_words(tgt_base)
            raw_words = set(_expand_lab(norm_raw).split())

            # Rule A: Same-brand twin at another location, or a direct ROR parent/child branch.
            same_brand = (
                bool(cur_nw)
                and bool(tgt_nw)
                and (cur_nw.issubset(tgt_nw) or tgt_nw.issubset(cur_nw))
                and org_types_compatible(cur_base, tgt_base)
            )
            ror_branch = _is_related_ror(cur_ror, tgt_ror)

            # Rule B: Generic disciplinary unit (e.g. ETH "Institute for Theoretical Physics" on Heidelberg)
            # or unprinted foreign institution (not named by words or acronym in `raw`).
            cur_acrs = {
                nm for nm, is_acr in extract_ror_names(cur_prof)
                if is_acr and re.fullmatch(r"[A-Z]{2,8}", nm)
            } if cur_prof else set()
            raw_acrs = set(_UPPER_ACR_RE.findall(raw))
            cur_acr_printed = bool(cur_acrs & raw_acrs)
            is_generic_unit = bool(_GENERIC_UNIT_NAME_RE.match(normalized(cur_base)))
            cur_not_printed = (not cur_acr_printed) and (not cur_nw or not cur_nw.issubset(raw_words))

            if same_brand or ror_branch:
                rule_kind = "same-brand" if same_brand else "ror-branch"
            elif is_generic_unit or cur_not_printed:
                rule_kind = "generic-unit" if is_generic_unit else "unprinted-foreign"
            else:
                continue

            corr_key = (pid, aid, cur_inst)
            if corr_key in seen_corr:
                continue
            seen_corr.add(corr_key)
            corrections.append((pid, aid, cur_inst, target_inst))
            if audit:
                _audit({
                    "action": "location-contradiction",
                    "paper_id": pid,
                    "author_id": aid,
                    "id_merge": cur_inst,
                    "id_keep": target_inst,
                    "from_location": cur_loc,
                    "to_location": hint,
                    "rule": f"{rule_kind}:{method}",
                })
        return corrections
    finally:
        if ctx is not None:
            ctx.__exit__(None, None, None)


def collapse_paper_local_institutions() -> list:
    """
    On any paper with >1 distinct institution, collapse a truncated institution
    name into its ORCID-verified superset for the same author on the same paper.
    Returns a list of (paper_id, author_id, old_inst_id, new_inst_id) corrections.
    """
    paper_data: dict[str, list] = defaultdict(list)
    from pipeline.db.institution_repo import get_paper_local_institutions
    for row in get_paper_local_institutions():
        paper_data[row[0]].append({
            "author_id": row[1], "orcid": row[2],
            "inst_id":   row[3], "inst_name": row[4], "ror": row[5],
        })
    corrections = []
    for paper_id, records in paper_data.items():
        # Identify ORCID-confirmed institution records on this paper
        verified: list[dict] = []
        for r in records:
            if not (r["orcid"] and r["ror"]):
                continue
            
            verified.append(r)

        if not verified:
            continue

        verified_ids = {v["inst_id"] for v in verified}
        for r in records:
            if r["inst_id"] in verified_ids:
                continue
            for v in verified:
                if (r["author_id"] == v["author_id"]
                        and r["inst_name"] and v["inst_name"]
                        and is_subset_name(r["inst_name"], v["inst_name"])):
                    logger.debug(f"    [Paper-Local] Paper {paper_id}: "
                          f"'{r['inst_name']}' → '{v['inst_name']}'")
                    corrections.append((paper_id, r['author_id'], r['inst_id'], v["inst_id"]))
                    break
    return corrections


def collapse_redundant_ror_shells() -> list[tuple[str, str, str, str]]:
    """Collapse redundant administrative ROR shells emitted from a single affiliation string.

    Targets strictly redundant shells on single-string, HAL-duplicated (deduplicated to 1 string),
    and multi-affiliation rows where an entire redundant chain originates from a single affiliation
    string, while preserving distinct stated universities/grandes écoles (e.g. ENS-PSL, École
    Polytechnique, UC Boulder), 2-level parent+child pairs (QuTech + TU Delft), multi-parent
    partnerships (CNRS + Sorbonne + LKB), and separate stated strings naming parent and child:
      1. Unstated ``... System`` university-system umbrellas (e.g. University of Colorado System ->
         University of Colorado Boulder) when ``system`` is absent from the raw strings.
      2. Non-university 3+-level intermediate ROR shells that share the top parent's acronym/prefix
         or child's prefix (e.g. CEA <- CEA Paris-Saclay <- CEA Paris-Saclay - Etablissement de Saclay).
      3. Generic internal department / national administrative division shells strictly between a
         top parent and child lab (e.g. University of Amsterdam <- Institute of Physics <- WZI;
         CNRS <- IN2P3 <- IPNL).

    Returns (paper_id, author_id, old_inst_id, target_inst_id) tuples for apply_paper_local_merges().
    """
    with open_staging() as conn:
        has_anomalies = bool(conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='anomalous_affiliations'"
        ).fetchone())
        anom_sql = (
            " AND NOT EXISTS (SELECT 1 FROM anomalous_affiliations an "
            "WHERE an.paper_id = a.paper_id AND an.author_id = a.author_id)"
            if has_anomalies else ""
        )
        rows = conn.execute(f"""
            SELECT a.paper_id, a.author_id,
                   COALESCE(a.corrected_institution_id, a.openalex_institution_id) AS cur_inst,
                   COALESCE(i.canonical_inst_id, a.corrected_institution_id, a.openalex_institution_id) AS canon_inst,
                   COALESCE(ic.display_name, i.display_name) AS display_name,
                   COALESCE(ic.ror, i.ror) AS ror,
                   a.raw_affiliation_strings
            FROM authorships a
            JOIN institutions i ON i.inst_id = COALESCE(a.corrected_institution_id, a.openalex_institution_id)
            LEFT JOIN institutions ic ON ic.inst_id = i.canonical_inst_id
            WHERE COALESCE(a.corrected_institution_id, a.openalex_institution_id) IS NOT NULL
              AND a.raw_affiliation_strings IS NOT NULL
              AND a.raw_affiliation_strings <> '[]'
              AND a.paper_id NOT IN (SELECT paper_id FROM duplicate_papers){anom_sql}
            ORDER BY a.paper_id, a.author_id, cur_inst
        """).fetchall()

    # Group by (paper_id, author_id), keeping only pairs with >=3 distinct canonical institutions.
    by_pair: dict[tuple[str, str], list[tuple[str, str, str, str | None]]] = defaultdict(list)
    raw_list_by_pair: dict[tuple[str, str], list[str]] = {}
    for pid, aid, cur_inst, canon_inst, disp_name, raw_ror, rjson in rows:
        by_pair[(pid, aid)].append((cur_inst, canon_inst, disp_name or "", bare_ror_id(raw_ror)))
        if (pid, aid) not in raw_list_by_pair:
            try:
                parsed = json.loads(rjson)
                if isinstance(parsed, list):
                    raw_list_by_pair[(pid, aid)] = deduplicate_affiliation_strings(
                        [s for s in parsed if isinstance(s, str)]
                    )
                else:
                    raw_list_by_pair[(pid, aid)] = []
            except (TypeError, json.JSONDecodeError):
                raw_list_by_pair[(pid, aid)] = []

    candidates: dict[tuple[str, str], list[tuple[str, str, str, str | None]]] = {}
    needed_rors: set[str] = set()
    for key, entries in by_pair.items():
        if not raw_list_by_pair.get(key):
            continue
        if len({c for _, c, _, _ in entries}) < 3:
            continue
        rors = {r for _, _, _, r in entries if r}
        if len(rors) < 3:
            continue
        candidates[key] = entries
        needed_rors.update(rors)

    if not candidates:
        return []

    profiles = load_local_ror_profiles(needed_rors)
    if not profiles:
        return []

    # Build child_ror -> set(parent_ror) from both parent and child relationship directions.
    parents_of: dict[str, set[str]] = defaultdict(set)
    acronyms_of: dict[str, set[str]] = {}
    names_of: dict[str, list[str]] = {}
    for rid, prof in profiles.items():
        acronyms_of[rid] = {
            _shell_norm(nm)
            for nm, is_acr in extract_ror_names(prof)
            if is_acr and len(nm) >= 2
        }
        names_of[rid] = [
            _shell_norm(nm)
            for nm, is_acr in extract_ror_names(prof)
            if not is_acr and _shell_norm(nm)
        ]
        for rel in prof.get("relationships") or []:
            rtype = (rel.get("type") or "").lower()
            other = bare_ror_id(rel.get("id"))
            if not other or other == rid:
                continue
            if rtype == "parent":
                parents_of[rid].add(other)
            elif rtype == "child":
                parents_of[other].add(rid)

    def _unique_top_ancestor(rid: str, present: set[str]) -> str | None:
        cur = rid
        visited = {cur}
        while True:
            in_set_parents = sorted(p for p in parents_of.get(cur, ()) if p in present and p not in visited)
            if not in_set_parents:
                return cur if cur != rid else None
            if len(in_set_parents) > 1:
                return None
            cur = in_set_parents[0]
            visited.add(cur)

    def _string_mentions_ror(norm_s: str, s_words: set[str], rid: str, disp_name: str) -> bool:
        if acronyms_of.get(rid, set()) & s_words:
            return True
        padded = f" {norm_s} "
        norm_disp = _shell_norm(disp_name)
        if norm_disp and f" {norm_disp} " in padded:
            return True
        nw = name_words(disp_name)
        if nw and nw.issubset(s_words):
            return True
        for alt in names_of.get(rid, ()):
            if len(alt) >= 4 and f" {alt} " in padded:
                return True
        return False

    corrections: list[tuple[str, str, str, str]] = []
    seen_corr: set[tuple[str, str, str]] = set()
    for (pid, aid), entries in sorted(candidates.items()):
        raw_list = raw_list_by_pair.get((pid, aid)) or []
        if not raw_list:
            continue
        str_norms = [(_shell_norm(s), set(_shell_norm(s).split())) for s in raw_list]
        all_raw_words: set[str] = set()
        for _, sw in str_norms:
            all_raw_words.update(sw)
        is_multi_string = len(raw_list) > 1

        present_rors = {r for _, _, _, r in entries if r}
        ror_to_info: dict[str, tuple[str, str]] = {}
        for cur_inst, _canon_inst, disp_name, r in entries:
            if r and r not in ror_to_info:
                ror_to_info[r] = (cur_inst, disp_name)

        children_in_set: dict[str, set[str]] = defaultdict(set)
        for r in present_rors:
            for p in parents_of.get(r, ()):
                if p in present_rors:
                    children_in_set[p].add(r)

        def _chain_contained_in_single_string(chain_rors: set[str]) -> bool:
            if not is_multi_string:
                return True
            touching = 0
            for norm_s, s_words in str_norms:
                if any(
                    _string_mentions_ror(norm_s, s_words, cr, ror_to_info[cr][1])
                    for cr in chain_rors
                    if cr in ror_to_info
                ):
                    touching += 1
                    if touching > 1:
                        return False
            return True

        for cur_inst, _canon_inst, disp_name, r in entries:
            if not r:
                continue
            norm_mid = _shell_norm(disp_name)
            cs = children_in_set.get(r, set())

            # Case 1: Unstated "... System" umbrella shell with a unique constituent child on the same row.
            if norm_mid.endswith(" system") and "system" not in all_raw_words and len(cs) == 1:
                child_ror = next(iter(cs))
                if not _chain_contained_in_single_string({r, child_ror}):
                    continue
                child_inst = ror_to_info[child_ror][0]
                corr_key = (pid, aid, cur_inst)
                if child_inst != cur_inst and corr_key not in seen_corr:
                    seen_corr.add(corr_key)
                    corrections.append((pid, aid, cur_inst, child_inst))
                continue

            # Cases 2 & 3: Strictly intermediate node (has both a child and a unique top ancestor in set).
            if not cs:
                continue
            top_ror = _unique_top_ancestor(r, present_rors)
            if not top_ror or top_ror == r:
                continue
            top_inst, top_name = ror_to_info[top_ror]
            if not top_inst or top_inst == cur_inst:
                continue

            norm_top = _shell_norm(top_name)
            mid_types = {t.lower() for t in (profiles.get(r) or {}).get("types") or []}

            is_generic_dept = bool(
                _GENERIC_ADMIN_SHELL_RE.search(norm_mid)
                or (norm_mid == "institute of physics" and _UNIV_PARENT_RE.search(norm_top))
            )
            is_non_edu_prefix_shell = (
                "education" not in mid_types
                and not _INDEPENDENT_EDU_RE.search(norm_mid)
                and (
                    any(norm_mid.startswith(acr + " ") for acr in acronyms_of.get(top_ror, set()))
                    or (norm_top and norm_mid.startswith(norm_top + " "))
                    or any(_shell_norm(ror_to_info[c][1]).startswith(norm_mid + " ") for c in cs)
                )
            )
            if not (is_generic_dept or is_non_edu_prefix_shell):
                continue

            # On multi-string rows, collapse only when the entire chain comes from a single affiliation string
            # (preserving rows where the author listed parent and child in separate affiliation strings).
            if not _chain_contained_in_single_string({r, top_ror, *cs}):
                continue

            corr_key = (pid, aid, cur_inst)
            if corr_key in seen_corr:
                continue
            seen_corr.add(corr_key)
            corrections.append((pid, aid, cur_inst, top_inst))

    return corrections


def merge_global_institutions_fuzzy() -> dict:
    """
    Merge same-location institutions with identical normalized identifying names in O(N) time,
    prioritizing ROR-verified and higher-paper-count survivors and preventing transitive bridges
    between distinct RORs.
    """
    from pipeline.core.institutions import _ascii, _institution_qualifiers, same_institution_name
    from pipeline.db.institution_repo import get_all_institutions

    insts = get_all_institutions()  # (inst_id, ror, openalex_id, display_name, location_code)
    paper_counts: dict[str, int] = {}
    with open_staging() as conn:
        for iid, cnt in conn.execute("""
            SELECT COALESCE(i.canonical_inst_id, a.corrected_institution_id, a.openalex_institution_id) AS eff_id,
                   COUNT(DISTINCT a.paper_id)
            FROM authorships a
            LEFT JOIN institutions i ON i.inst_id = COALESCE(a.corrected_institution_id, a.openalex_institution_id)
            WHERE COALESCE(a.corrected_institution_id, a.openalex_institution_id) IS NOT NULL
              AND a.paper_id NOT IN (SELECT paper_id FROM duplicate_papers)
            GROUP BY eff_id
        """):
            if iid:
                paper_counts[iid] = int(cnt)

    # Exact-key O(N) bucketing mirrors same_institution_name(..., allow_suffix=False).
    buckets: dict[tuple, list[tuple]] = defaultdict(list)
    for row in insts:
        inst_id, raw_ror, oa_id, disp_name, loc = row
        if not disp_name or not loc:
            continue
        nw = name_words(disp_name)
        if nw:
            key = (loc, "nw", nw, _institution_qualifiers(disp_name))
        else:
            ascii_name = _ascii(disp_name).strip()
            if not ascii_name:
                continue
            key = (loc, "raw", ascii_name)
        buckets[key].append((inst_id, bare_ror_id(raw_ror), oa_id, disp_name, loc))

    def _survivor_rank(item: tuple) -> tuple:
        inst_id, bare_r, oa_id, disp_name, _loc = item
        return (
            not bool(bare_r),
            -paper_counts.get(inst_id, 0),
            not bool(oa_id or inst_id.startswith("I")),
            -len(disp_name),
            inst_id,
        )

    merges: dict[str, str] = {}
    for bucket in buckets.values():
        if len(bucket) < 2:
            continue
        ordered = sorted(bucket, key=_survivor_rank)
        # Partition into ROR-safe, org-type-compatible clusters so distinct RORs are never bridged.
        clusters: list[dict] = []
        for item in ordered:
            inst_id, bare_r, _oa_id, disp_name, _loc = item
            if bare_r:
                # Try matching an existing cluster with the exact same bare ROR and compatible org types.
                placed = False
                for cl in clusters:
                    if cl["ror"] == bare_r and all(same_institution_name(disp_name, m[3]) for m in cl["members"]):
                        cl["members"].append(item)
                        placed = True
                        break
                if not placed:
                    clusters.append({"ror": bare_r, "members": [item]})
            else:
                compat_ror = [
                    cl for cl in clusters
                    if cl["ror"] is not None and all(same_institution_name(disp_name, m[3]) for m in cl["members"])
                ]
                # Ambiguous bridge matching >=2 distinct ROR clusters: refuse to merge.
                if len(compat_ror) > 1:
                    continue
                if len(compat_ror) == 1:
                    compat_ror[0]["members"].append(item)
                    continue
                compat_no_ror = [
                    cl for cl in clusters
                    if cl["ror"] is None and all(same_institution_name(disp_name, m[3]) for m in cl["members"])
                ]
                if compat_no_ror:
                    compat_no_ror[0]["members"].append(item)
                else:
                    clusters.append({"ror": None, "members": [item]})

        for cl in clusters:
            members = cl["members"]
            if len(members) < 2:
                continue
            members.sort(key=_survivor_rank)
            keep = members[0]
            for other in members[1:]:
                merges[other[0]] = keep[0]
                logger.debug(
                    f"    [Fuzzy Global] Global Inst Merge ({keep[4]}): '{other[3]}' ({other[0]}) -> '{keep[3]}' ({keep[0]})"
                )

    return merges
