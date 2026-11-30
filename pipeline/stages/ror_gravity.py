import json
import logging
import math
import sqlite3
from collections import defaultdict

from pipeline.clients.ror_client import bare_ror_id, extract_ror_coords, extract_ror_location, get_ror_profile
from pipeline.core.institutions import raw_string_mentions_location, same_institution_name
from pipeline.db.connection import open_staging
from pipeline.db.institution_repo import get_author_inst_histories

logger = logging.getLogger('merge.ror_gravity')


def haversine(lat1, lon1, lat2, lon2):
    R = 6371
    dLat = math.radians(lat2 - lat1)
    dLon = math.radians(lon2 - lon1)
    a = (math.sin(dLat/2) * math.sin(dLat/2) +
         math.cos(math.radians(lat1)) * math.cos(math.radians(lat2)) *
         math.sin(dLon/2) * math.sin(dLon/2))
    a = min(1.0, max(0.0, a))
    c = 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))
    return R * c

# Statistical thresholds for author-history gravity correction.
# Uncorroborated counts require exact one-sided binomial p <= GRAVITY_ALPHA (under H0: p = 0.5)
# AND at least GRAVITY_MIN_PAPERS with >=3x majority, rejecting small-sample 2-vs-1 / 3-vs-1 noise.
# When the minority row's printed affiliation explicitly names the majority institution's location,
# GRAVITY_CONFIRMED_MIN_PAPERS (3 vs 1) suffices.
GRAVITY_ALPHA = 0.01
GRAVITY_MIN_PAPERS = 4
GRAVITY_MARGIN = 3
GRAVITY_CONFIRMED_MIN_PAPERS = 3


def binomial_upper_tail(k: int, n: int) -> float:
    """Exact one-sided Binomial(n, 0.5) upper tail probability P(X >= k)."""
    if n <= 0 or k <= 0:
        return 1.0
    if k > n:
        return 0.0
    total = sum(math.comb(n, i) for i in range(k, n + 1))
    return float(math.ldexp(total, -n))


def gravity_direction(r1, r2, *, confirmed_keep: bool = False):
    """(keep, merge) for two of an author's institution records (author, inst_id, name, location, papers, ror), or None
    when the paper-count asymmetry is not statistically decisive."""
    n1, n2 = int(r1[4]), int(r2[4])
    if n1 == n2 or (n1 <= 0 and n2 <= 0):
        return None
    hi, lo = (r1, r2) if n1 > n2 else (r2, r1)
    k, m = int(hi[4]), int(lo[4])
    if confirmed_keep:
        if k >= GRAVITY_CONFIRMED_MIN_PAPERS and k >= GRAVITY_MARGIN * max(m, 1):
            return hi, lo
        return None
    if k >= GRAVITY_MIN_PAPERS and k >= GRAVITY_MARGIN * max(m, 1) and binomial_upper_tail(k, k + m) <= GRAVITY_ALPHA:
        return hi, lo
    return None


def _load_author_inst_raw_strings() -> dict[tuple[str, str], list[str]]:
    """Map (canonical_author_id, canonical_inst_id) -> printed affiliation strings from staging."""
    by_pair: dict[tuple[str, str], list[str]] = defaultdict(list)
    try:
        with open_staging() as conn:
            has_anomalies = bool(conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='anomalous_affiliations'"
            ).fetchone())
            anomaly_sql = (
                " AND NOT EXISTS (SELECT 1 FROM anomalous_affiliations an "
                "WHERE an.paper_id = a.paper_id AND an.author_id = a.author_id)"
                if has_anomalies else ""
            )
            for auth_id, inst_id, raw_str, raw_json in conn.execute(f"""
                SELECT COALESCE(au.canonical_author_id, a.author_id),
                       COALESCE(i.canonical_inst_id, a.corrected_institution_id, a.openalex_institution_id),
                       a.raw_affiliation_string,
                       a.raw_affiliation_strings
                FROM authorships a
                JOIN authors au ON au.author_id = a.author_id
                JOIN institutions i ON i.inst_id = COALESCE(a.corrected_institution_id, a.openalex_institution_id)
                WHERE COALESCE(a.corrected_institution_id, a.openalex_institution_id) IS NOT NULL
                  AND a.paper_id NOT IN (SELECT paper_id FROM duplicate_papers){anomaly_sql}
            """):
                if raw_str:
                    by_pair[(auth_id, inst_id)].append(raw_str)
                elif raw_json:
                    try:
                        parsed = json.loads(raw_json)
                        if isinstance(parsed, list):
                            by_pair[(auth_id, inst_id)].extend(s for s in parsed if isinstance(s, str) and s)
                    except (TypeError, json.JSONDecodeError):
                        pass
            for auth_id, inst_id, raw_str in conn.execute("""
                SELECT COALESCE(au.canonical_author_id, r.author_id),
                       COALESCE(i.canonical_inst_id, r.inst_id),
                       r.raw_string
                FROM recovered_affiliations r
                JOIN authors au ON au.author_id = r.author_id
                JOIN institutions i ON i.inst_id = r.inst_id
                WHERE r.raw_string IS NOT NULL
                  AND r.paper_id NOT IN (SELECT paper_id FROM duplicate_papers)
            """):
                by_pair[(auth_id, inst_id)].append(raw_str)
    except sqlite3.OperationalError:
        return {}
    return by_pair


def run_ror_phases():
    logger.info("\n  STAGE: ROR Gravity Correction\n")
    histories = get_author_inst_histories()

    auth_blocks = defaultdict(list)
    for row in histories:
        auth_blocks[row[0]].append(row)

    author_inst_merges = []
    gravity_anomalies = 0
    profiles: dict[str, dict | None] = {}
    raw_strings_by_pair: dict[tuple[str, str], list[str]] | None = None

    def profile(ror: str) -> dict | None:
        if ror not in profiles:
            profiles[ror] = get_ror_profile(ror)
        return profiles[ror]

    def get_raw_strings(auth_id: str, inst_id: str) -> list[str]:
        nonlocal raw_strings_by_pair
        if raw_strings_by_pair is None:
            raw_strings_by_pair = _load_author_inst_raw_strings()
        return raw_strings_by_pair.get((auth_id, inst_id), [])

    for auth_id, records in auth_blocks.items():
        if len(records) < 2:
            continue

        for i in range(len(records)):
            for j in range(i+1, len(records)):
                r1, r2 = records[i], records[j]

                ror1, ror2 = r1[5], r2[5]
                if not ror1 or not ror2 or ror1 == ror2:
                    continue

                # Match normalized display names (with org-type compatibility) before fetching ROR profiles.
                if not r1[2] or not r2[2] or not same_institution_name(r1[2], r2[2], allow_suffix=True):
                    continue

                p1 = profile(ror1)
                p2 = profile(ror2)

                if not p1 or not p2:
                    continue

                c1 = extract_ror_location(p1)
                c2 = extract_ror_location(p2)
                coord1 = extract_ror_coords(p1)
                coord2 = extract_ror_coords(p2)

                is_distant = False
                if c1 and c2 and c1 != c2:
                    is_distant = True
                elif coord1 and coord2 and haversine(coord1[0], coord1[1], coord2[0], coord2[1]) > 5000:
                    is_distant = True

                if not is_distant:
                    continue

                r1_clean = bare_ror_id(ror1)
                r2_clean = bare_ror_id(ror2)
                related = (
                    any(bare_ror_id(rel.get('id')) == r2_clean for rel in p1.get('relationships', []))
                    or any(bare_ror_id(rel.get('id')) == r1_clean for rel in p2.get('relationships', []))
                )

                if not related:
                    if int(r1[4]) == int(r2[4]):
                        continue
                    cand_keep, cand_merge = (r1, r2) if int(r1[4]) > int(r2[4]) else (r2, r1)
                    keep_c, merge_c = (c1, c2) if cand_keep is r1 else (c2, c1)
                    keep_city = (coord1[2] if coord1 else None) if cand_keep is r1 else (coord2[2] if coord2 else None)
                    merge_city = (coord2[2] if coord2 else None) if cand_keep is r1 else (coord1[2] if coord1 else None)

                    raws = get_raw_strings(auth_id, cand_merge[1])
                    if any(raw_string_mentions_location(s, merge_c, merge_city, other_city=keep_city) for s in raws):
                        logger.debug(
                            f"      [Gravity Refused] Author {auth_id}: raw affiliation explicitly confirms "
                            f"'{cand_merge[2]}' ({merge_c}/{merge_city})"
                        )
                        continue
                    confirmed_keep = any(
                        raw_string_mentions_location(s, keep_c, keep_city, other_city=merge_city) for s in raws
                    )
                    direction = gravity_direction(r1, r2, confirmed_keep=confirmed_keep)
                    if direction is None:
                        continue
                    keep_r, merge_r = direction
                    keep, merge = keep_r[1], merge_r[1]
                    keep_name, merge_name = keep_r[2], merge_r[2]

                    author_inst_merges.append((auth_id, merge, keep))
                    gravity_anomalies += 1
                    logger.info(f"      Gravity Fix (Author {auth_id}): '{merge_name}' ({merge_c}) merged into '{keep_name}' ({keep_c})")

    logger.info(f"  ✓  Geographic Gravity Anomalies resolved: {gravity_anomalies} anomalies")
    return author_inst_merges


def correct_author_gravity_fallback() -> list[tuple]:
    """
    Identify and correct cross-location twin misattributions based on author history.
    Acts as a fallback for cross-location anomalies where at least one side lacks a ROR ID.
    """
    histories = get_author_inst_histories()
    auth_blocks = defaultdict(list)
    for row in histories:
        auth_blocks[row[0]].append(row)

    author_inst_merges = []
    raw_strings_by_pair: dict[tuple[str, str], list[str]] | None = None

    def get_raw_strings(auth_id: str, inst_id: str) -> list[str]:
        nonlocal raw_strings_by_pair
        if raw_strings_by_pair is None:
            raw_strings_by_pair = _load_author_inst_raw_strings()
        return raw_strings_by_pair.get((auth_id, inst_id), [])

    for auth_id, records in auth_blocks.items():
        if len(records) < 2:
            continue
        for i in range(len(records)):
            for j in range(i + 1, len(records)):
                r1, r2 = records[i], records[j]
                if r1[3] and r2[3] and r1[3] != r2[3] and r1[2] and r2[2] and same_institution_name(r1[2], r2[2], allow_suffix=True):
                    # If both have ROR IDs, run_ror_phases already decided them; fallback applies when at least one lacks a ROR ID.
                    if r1[5] and r2[5]:
                        continue
                    if int(r1[4]) == int(r2[4]):
                        continue
                    cand_keep, cand_merge = (r1, r2) if int(r1[4]) > int(r2[4]) else (r2, r1)
                    raws = get_raw_strings(auth_id, cand_merge[1])
                    if any(raw_string_mentions_location(s, cand_merge[3]) for s in raws):
                        logger.debug(
                            f"    [Gravity Fallback Refused] Author {auth_id}: raw affiliation confirms '{cand_merge[2]}' ({cand_merge[3]})"
                        )
                        continue
                    confirmed_keep = any(raw_string_mentions_location(s, cand_keep[3]) for s in raws)
                    direction = gravity_direction(r1, r2, confirmed_keep=confirmed_keep)
                    if direction is None:
                        continue
                    keep_r, merge_r = direction
                    keep, merge = keep_r[1], merge_r[1]
                    author_inst_merges.append((auth_id, merge, keep))
                    logger.debug(f"    [Gravity Fallback] Gravity Anomaly Fixed for author {auth_id}: '{r1[2]}' ({r1[3]}) vs '{r2[2]}' ({r2[3]}) -> kept {keep}")
    return author_inst_merges
