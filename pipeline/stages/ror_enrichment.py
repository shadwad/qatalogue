from collections import defaultdict
import logging
import urllib.parse

from pipeline.clients.ror_client import (
    bare_ror_id,
    extract_ror_location,
    fetch_ror_api,
    has_ror_dump,
    load_local_ror_profiles,
    lookup_ror_by_name,
)
from pipeline.core.audit import _audit
from pipeline.db.connection import open_staging

logger = logging.getLogger(__name__)
MAX_SUCCESSOR_HOPS = 5


def search_ror_by_name(name):
    encoded = urllib.parse.quote(name)
    url = f"https://api.ror.org/v2/organizations?query={encoded}"
    res = fetch_ror_api(url)
    if res and 'items' in res:
        return res['items'][:5]
    return []


def extract_names(item):
    names = []
    # ROR v2
    for n in item.get('names', []):
        if 'value' in n:
            names.append(n['value'].lower().strip())
    # ROR v1 fallback
    if 'name' in item:
        names.append(item['name'].lower().strip())
    for a in item.get('aliases', []):
        names.append(a.lower().strip())
    return names


def choose_ror(name: str, items: list[dict]) -> tuple[str, str] | None:
    """Return (bare_ror_id, location_code) when exactly one ROR record matches `name`, otherwise None."""
    target = (name or "").lower().strip()
    exact = [item for item in items if target and target in extract_names(item)]
    if len(exact) != 1:
        return None
    # Store bare id (e.g. "04eswfz98"); ROR API returns full URLs.
    ror = bare_ror_id(exact[0].get('id'))
    location = extract_ror_location(exact[0])
    return (ror, location) if ror and location else None


def enrich_missing_locations(use_apis: bool = True):
    logger.info("\n  STAGE: ROR Location Enrichment\n")
    corrections = 0
    offline_dump = has_ror_dump()
    with open_staging() as conn:
        c = conn.cursor()

        c.execute("""
            SELECT inst_id, ror, display_name
            FROM institutions
            WHERE location_code IS NULL OR location_code = '' OR location_code = 'unknown'
        """)
        missing_insts = c.fetchall()

        logger.info(f"    [Enrichment] Found {len(missing_insts)} institutions missing location codes.")

        existing_rors = [rid for _, raw_ror, _ in missing_insts if (rid := bare_ror_id(raw_ror))]
        existing_profiles = load_local_ror_profiles(existing_rors) if existing_rors else {}

        ambiguous = 0
        for inst_id, raw_ror, name in missing_insts:
            existing_rid = bare_ror_id(raw_ror)
            if existing_rid:
                # Never overwrite an existing valid ROR ID: resolve its location directly.
                prof = existing_profiles.get(existing_rid)
                if prof is None and use_apis:
                    from pipeline.clients.ror_client import get_ror_profile
                    prof = get_ror_profile(existing_rid)
                location = extract_ror_location(prof) if prof else None
                if location:
                    logger.info(f"    [Enrichment] Resolved existing ROR '{name}' ({existing_rid}) to {location}")
                    c.execute("UPDATE institutions SET location_code = ? WHERE inst_id = ?", (location, inst_id))
                    corrections += 1
                continue
            if not name:
                continue
            items = lookup_ror_by_name(name, include_acronyms=False) if offline_dump else []
            if not items and not offline_dump and use_apis:
                items = search_ror_by_name(name)
            choice = choose_ror(name, items)
            if choice is None:
                ambiguous += sum(1 for item in items if name.lower().strip() in extract_names(item)) > 1
                continue
            ror, location = choice
            logger.info(f"    [Enrichment] Resolved '{name}' to {location} ({ror})")
            c.execute("UPDATE institutions SET ror = ?, location_code = ? WHERE inst_id = ?", (ror, location, inst_id))
            corrections += 1
        if ambiguous:
            logger.info(f"    [Enrichment] Left {ambiguous} name(s) that several ROR organizations share unresolved")

    return corrections


def reconcile_ror_locations() -> int:
    """Prefer ROR's ISO-2 location code over OpenAlex's when locally cached ROR profiles disagree."""
    updates: list[tuple[str, str, str, str | None]] = []
    with open_staging() as conn:
        rows = conn.execute("""
            SELECT inst_id, ror, display_name, location_code
            FROM institutions
            WHERE ror IS NOT NULL AND ror <> ''
            ORDER BY inst_id
        """).fetchall()
        ror_ids = [rid for _, raw, _, _ in rows if (rid := bare_ror_id(raw))]
        profiles = load_local_ror_profiles(ror_ids)
        for inst_id, raw_ror, name, current_loc in rows:
            rid = bare_ror_id(raw_ror)
            if not rid or rid not in profiles:
                continue
            ror_loc = extract_ror_location(profiles[rid])
            if not ror_loc or len(ror_loc) != 2:
                continue
            cur_norm = (current_loc or "").strip().upper()
            if cur_norm != ror_loc.upper():
                updates.append((ror_loc.upper(), inst_id, name or inst_id, current_loc))
        if updates:
            conn.executemany(
                "UPDATE institutions SET location_code = ? WHERE inst_id = ?",
                [(new_loc, inst_id) for new_loc, inst_id, _, _ in updates],
            )
            for new_loc, inst_id, name, old_loc in updates:
                logger.info(f"    [ROR location] {inst_id} ({name}): {old_loc or 'NULL'} → {new_loc}")
    return len(updates)


def merge_same_ror_institutions() -> dict[str, str]:
    """Consolidate distinct staging institution rows that carry the exact same bare ROR ID."""
    with open_staging() as conn:
        rows = conn.execute("""
            SELECT i.inst_id, i.ror, i.display_name, i.location_code,
                   COUNT(DISTINCT a.paper_id) AS paper_count
            FROM institutions i
            LEFT JOIN authorships a
              ON a.openalex_institution_id = i.inst_id
             AND a.paper_id NOT IN (SELECT paper_id FROM duplicate_papers)
            WHERE i.ror IS NOT NULL AND i.ror <> ''
              AND (i.canonical_inst_id IS NULL OR i.canonical_inst_id = i.inst_id)
            GROUP BY i.inst_id
            ORDER BY i.inst_id
        """).fetchall()

    by_ror: dict[str, list[tuple[str, str, str | None, int]]] = defaultdict(list)
    for inst_id, raw_ror, name, loc, n_papers in rows:
        rid = bare_ror_id(raw_ror)
        if rid:
            by_ror[rid].append((inst_id, name or "", loc, int(n_papers or 0)))

    merges: dict[str, str] = {}
    for rid, members in sorted(by_ror.items()):
        if len(members) < 2:
            continue
        members.sort(key=lambda m: (
            -int(m[0].startswith("I")),
            -m[3],
            -int(bool(m[2])),
            -len(m[1]),
            m[0],
        ))
        keep_id, keep_name, _, _ = members[0]
        for merge_id, merge_name, _, _ in members[1:]:
            merges[merge_id] = keep_id
            _audit({
                "action": "ror-same-id",
                "id_keep": keep_id,
                "id_merge": merge_id,
                "ror": rid,
            })
            logger.info(f"    [Same ROR] '{merge_name}' ({merge_id}) → '{keep_name}' ({keep_id}) [ror:{rid}]")
    return merges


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


def _resolve_active_successor_chain(
    start_rid: str,
    profiles: dict[str, dict],
    staged_rors: set[str],
) -> tuple[str, dict | None] | None:
    """Follow unique ROR successor pointers up to MAX_SUCCESSOR_HOPS to a unique active ROR."""
    visited = {start_rid}
    cur = start_rid
    for _ in range(MAX_SUCCESSOR_HOPS):
        prof = profiles.get(cur)
        if not prof:
            return None
        successors = sorted({
            succ_rid
            for rel in prof.get("relationships") or []
            if (rel.get("type") or "").lower() == "successor"
            and (succ_rid := bare_ror_id(rel.get("id")))
            and succ_rid != cur
        })
        if len(successors) != 1:
            return None
        nxt = successors[0]
        if nxt in visited:
            return None
        visited.add(nxt)
        if nxt not in profiles:
            fetched = load_local_ror_profiles([nxt])
            profiles.update(fetched)
        nxt_prof = profiles.get(nxt)
        if nxt_prof:
            if (nxt_prof.get("status") or "active").lower() == "active":
                return nxt, nxt_prof
            cur = nxt
            continue
        if nxt in staged_rors:
            return nxt, None
        return None
    return None


def _ensure_successor_in_staging(
    conn,
    succ_rid: str,
    succ_prof: dict | None,
    ror_to_inst: dict[str, str],
    inst_names: dict[str, str],
    *,
    oa_client=None,
    use_apis: bool = True,
) -> tuple[str | None, object]:
    """Return staging inst_id for active successor ROR, creating one via OpenAlex or local ROR dump if unstaged."""
    existing = ror_to_inst.get(succ_rid)
    if existing:
        return existing, oa_client
    if use_apis:
        if oa_client is None:
            from pipeline.clients.openalex_client import OpenAlexClient
            oa_client = OpenAlexClient()
        entity = oa_client.get_entity(f"institutions/ror:{succ_rid}")
        if entity and entity.get("id"):
            inst_id = entity["id"].split("/")[-1]
            name = entity.get("display_name") or _ror_display_name(succ_prof) or inst_id
            loc = entity.get("country_code") or (extract_ror_location(succ_prof) if succ_prof else None)
            conn.execute("""
                INSERT OR IGNORE INTO institutions (inst_id, ror, openalex_id, display_name, location_code)
                VALUES (?, ?, ?, ?, ?)
            """, (inst_id, succ_rid, inst_id, name, loc))
            ror_to_inst[succ_rid] = inst_id
            inst_names[inst_id] = name
            return inst_id, oa_client
    name = _ror_display_name(succ_prof)
    if not name:
        return None, oa_client
    loc = extract_ror_location(succ_prof) if succ_prof else None
    inst_id = f"ROR_{succ_rid}"
    conn.execute("""
        INSERT OR IGNORE INTO institutions (inst_id, ror, openalex_id, display_name, location_code)
        VALUES (?, ?, NULL, ?, ?)
    """, (inst_id, succ_rid, name, loc))
    ror_to_inst[succ_rid] = inst_id
    inst_names[inst_id] = name
    return inst_id, oa_client


def merge_inactive_ror_successors(use_apis: bool = True) -> dict[str, str]:
    """Map inactive/withdrawn ROR institutions transitively (<=5 hops) to their unique active successor inst_id."""
    with open_staging() as conn:
        rows = conn.execute("""
            SELECT inst_id, ror, display_name
            FROM institutions
            WHERE ror IS NOT NULL AND ror <> ''
              AND (canonical_inst_id IS NULL OR canonical_inst_id = inst_id)
            ORDER BY inst_id
        """).fetchall()

        ror_to_inst: dict[str, str] = {}
        inst_names: dict[str, str] = {}
        for inst_id, raw_ror, display_name in rows:
            rid = bare_ror_id(raw_ror)
            if not rid:
                continue
            ror_to_inst.setdefault(rid, inst_id)
            inst_names[inst_id] = display_name or inst_id

        staged_rors = set(ror_to_inst)
        profiles = load_local_ror_profiles(staged_rors)
        merges: dict[str, str] = {}
        oa_client = None

        for inst_id, raw_ror, display_name in rows:
            rid = bare_ror_id(raw_ror)
            if not rid:
                continue
            prof = profiles.get(rid)
            if not prof:
                continue
            status = (prof.get("status") or "active").lower()
            if status == "active":
                continue
            resolved = _resolve_active_successor_chain(rid, profiles, staged_rors)
            if not resolved:
                continue
            succ_rid, succ_prof = resolved
            succ_inst, oa_client = _ensure_successor_in_staging(
                conn, succ_rid, succ_prof, ror_to_inst, inst_names, oa_client=oa_client, use_apis=use_apis
            )
            if not succ_inst or succ_inst == inst_id:
                continue
            merges[inst_id] = succ_inst
            _audit({
                "action": "ror-inactive-successor",
                "id_keep": succ_inst,
                "id_merge": inst_id,
                "ror_keep": succ_rid,
                "ror_merge": rid,
            })
            logger.info(
                f"    [ROR Successor] '{display_name}' ({inst_id}, {status}) → "
                f"'{inst_names.get(succ_inst, succ_inst)}' ({succ_inst})"
            )

    return merges


if __name__ == "__main__":
    enrich_missing_locations()
