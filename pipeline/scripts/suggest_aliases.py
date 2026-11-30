#!/usr/bin/env python3
"""
Offline maintenance helper: surface the top unmatched raw affiliation strings in staging.db
and propose verified CC0 ROR (and optional CC0 Wikidata SPARQL) alias entries for manual review
into data/institution_aliases.json.

Never part of `make all`. Runs strictly read-only against staging.db and api_cache.db unless
`--wikidata` is passed to query Wikidata's public CC0 SPARQL endpoint for remaining misses.

Usage:
  PYTHONPATH=. ./.venv/bin/python3 pipeline/scripts/suggest_aliases.py [--top 50] [--min-count 3] [--json] [--wikidata]
"""
from __future__ import annotations

import argparse
import json
import logging
import re
import urllib.error
import urllib.parse
from collections import Counter, defaultdict
from pathlib import Path

from pipeline.clients import ror_client
from pipeline.clients.http_retry import doubling, request
from pipeline.core.api_config import get_email
from pipeline.core.institutions import detect_location_hint, learn_location_names
from pipeline.db.connection import STAGING_DB_PATH, open_readonly
from pipeline.stages.affiliations import (
    alias_match_candidates,
    is_pseudo_affiliation,
    load_institution_aliases,
    primary_org_segment,
)

logger = logging.getLogger("suggest_aliases")
WIKIDATA_SPARQL_URL = "https://query.wikidata.org/sparql"


def _load_staging_ror_to_inst(conn) -> dict[str, str]:
    """Map bare ROR ID -> canonical staging inst_id (preferring canonical institutions)."""
    out: dict[str, str] = {}
    for inst_id, canon_id, ror in conn.execute(
        "SELECT inst_id, COALESCE(canonical_inst_id, inst_id), ror FROM institutions "
        "WHERE ror IS NOT NULL AND TRIM(ror) <> '' ORDER BY inst_id"
    ):
        bare = ror_client.bare_ror_id(ror)
        if bare and bare not in out:
            out[bare] = canon_id or inst_id
    return out


def find_unmatched_segments(
    conn,
    *,
    min_count: int = 3,
    top: int = 50,
    existing_aliases: dict[str, dict] | None = None,
) -> list[dict]:
    """Find top unmatched normalized organization segments across staging authorships."""
    known = existing_aliases if existing_aliases is not None else load_institution_aliases()
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    dup_sql = "AND a.paper_id NOT IN (SELECT paper_id FROM duplicate_papers)" if "duplicate_papers" in tables else ""
    rec_sql = (
        "AND NOT EXISTS (SELECT 1 FROM recovered_affiliations r WHERE r.paper_id = a.paper_id AND r.author_id = a.author_id)"
        if "recovered_affiliations" in tables else ""
    )

    auth_cols = {r[1] for r in conn.execute("PRAGMA table_info(authorships)")}
    has_strings_json = "raw_affiliation_strings" in auth_cols
    json_col = "a.raw_affiliation_strings" if has_strings_json else "NULL"
    raw_filter = (
        "((a.raw_affiliation_string IS NOT NULL AND TRIM(a.raw_affiliation_string) <> '') "
        "OR (a.raw_affiliation_strings IS NOT NULL AND TRIM(a.raw_affiliation_strings) NOT IN ('', '[]')))"
        if has_strings_json
        else "(a.raw_affiliation_string IS NOT NULL AND TRIM(a.raw_affiliation_string) <> '')"
    )

    counts: Counter[str] = Counter()
    examples: dict[str, Counter[str]] = defaultdict(Counter)
    locations: dict[str, Counter[str]] = defaultdict(Counter)
    seen_per_authorship: set[tuple[str, str, str]] = set()

    rows = conn.execute(f"""
        SELECT DISTINCT a.paper_id, a.author_id, a.raw_affiliation_string, {json_col}
        FROM authorships a
        WHERE a.openalex_institution_id IS NULL
          AND {raw_filter}
          {dup_sql}
          {rec_sql}
    """)
    for pid, aid, raw_single, raw_json in rows:
        raw_items: list[str] = []
        if isinstance(raw_single, str) and raw_single.strip():
            raw_items.append(raw_single)
        if isinstance(raw_json, str) and raw_json.strip():
            try:
                parsed = json.loads(raw_json)
            except ValueError:
                parsed = None
            if isinstance(parsed, list):
                for entry in parsed:
                    if isinstance(entry, str) and entry.strip():
                        raw_items.append(entry)
        for raw in raw_items:
            if is_pseudo_affiliation(raw):
                continue
            if any(cand in known for cand in alias_match_candidates(raw)):
                continue
            seg = primary_org_segment(raw)
            if not seg or len(seg) < 3 or seg in known:
                continue
            key = (pid, aid, seg)
            if key in seen_per_authorship:
                continue
            seen_per_authorship.add(key)
            counts[seg] += 1
            examples[seg][raw.strip()] += 1
            hint = detect_location_hint(raw)
            if hint:
                locations[seg][hint] += 1

    out: list[dict] = []
    for seg, count in counts.most_common():
        if count < min_count:
            break
        sample = examples[seg].most_common(1)[0][0]
        top_location = locations[seg].most_common(1)[0][0] if locations[seg] else None
        out.append({
            "key": seg,
            "count": count,
            "sample": sample,
            "location_hint": top_location,
        })
        if len(out) >= top:
            break
    return out


def _match_local_ror(segment: str, location_hint: str | None) -> dict | None:
    """Resolve `segment` against the local CC0 ROR v2 bulk dump (zero HTTP)."""
    hits = ror_client.lookup_ror_by_name(segment, include_acronyms=False)
    if not hits and location_hint:
        hits = ror_client.lookup_ror_by_name(segment, include_acronyms=True)
    if not hits:
        return None
    if location_hint:
        location_hits = [h for h in hits if ror_client.extract_ror_location(h) == location_hint]
        if len(location_hits) == 1:
            rec = location_hits[0]
            return {
                "ror": ror_client.bare_ror_id(rec.get("id")),
                "name": ror_client.extract_ror_display_name(rec),
                "location": ror_client.extract_ror_location(rec),
                "source": "ror_dump",
            }
    if len(hits) == 1:
        rec = hits[0]
        return {
            "ror": ror_client.bare_ror_id(rec.get("id")),
            "name": ror_client.extract_ror_display_name(rec),
            "location": ror_client.extract_ror_location(rec),
            "source": "ror_dump",
        }
    return None


def query_wikidata_ror(org_name: str, *, timeout: int = 20) -> dict | None:
    """Query Wikidata's public CC0 SPARQL endpoint for an organization carrying a verified ROR ID (P6782)."""
    cleaned = re.sub(r'[\x00-\x1f\x7f\\"]+', " ", org_name or "")
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if not cleaned:
        return None
    sparql = (
        "SELECT ?item ?itemLabel ?ror WHERE { "
        f'  ?item rdfs:label "{cleaned}"@en . '
        "  ?item wdt:P6782 ?ror . "
        '  SERVICE wikibase:label { bd:serviceParam wikibase:language "en". } '
        "} LIMIT 3"
    )
    url = f"{WIKIDATA_SPARQL_URL}?" + urllib.parse.urlencode({"query": sparql, "format": "json"})
    headers = {
        "User-Agent": f"Qatalogue-AliasSuggester (mailto:{get_email()})",
        "Accept": "application/sparql-results+json",
    }
    try:
        data = request(
            url,
            headers=headers,
            timeout=timeout,
            attempts=2,
            pause=1.0,
            backoff=doubling(start=2),
            parse=lambda body: json.loads(body.decode("utf-8")),
        )
    except (urllib.error.HTTPError, urllib.error.URLError, Exception) as e:
        logger.warning(f"Wikidata SPARQL lookup failed for {org_name!r}: {e}")
        return None
    bindings = ((data or {}).get("results") or {}).get("bindings") or []
    rors = {
        ror_client.bare_ror_id((b.get("ror") or {}).get("value")): b
        for b in bindings
        if ror_client.bare_ror_id((b.get("ror") or {}).get("value"))
    }
    if len(rors) != 1:
        return None
    rid, b = next(iter(rors.items()))
    qid = ((b.get("item") or {}).get("value") or "").rsplit("/", 1)[-1]
    label = ((b.get("itemLabel") or {}).get("value") or "").strip()
    return {
        "ror": rid,
        "name": label or cleaned,
        "wikidata_qid": qid or None,
        "source": "wikidata",
    }


def suggest_aliases(
    conn,
    *,
    top: int = 50,
    min_count: int = 3,
    use_wikidata: bool = False,
    aliases_path: Path | None = None,
) -> list[dict]:
    """Return ranked unmatched affiliation segments annotated with verified ROR / Wikidata proposals."""
    existing = load_institution_aliases(aliases_path)
    ror_to_inst = _load_staging_ror_to_inst(conn)
    segments = find_unmatched_segments(conn, min_count=min_count, top=top, existing_aliases=existing)
    results: list[dict] = []
    for item in segments:
        proposal = _match_local_ror(item["key"], item["location_hint"])
        if proposal is None and use_wikidata:
            raw_first_seg = item["sample"].split(",")[0].strip()
            proposal = query_wikidata_ror(raw_first_seg)
        if proposal and proposal.get("ror") in ror_to_inst:
            proposal["inst_id"] = ror_to_inst[proposal["ror"]]
        results.append({**item, "proposal": proposal})
    return results


def format_json_suggestions(suggestions: list[dict]) -> dict[str, dict]:
    """Format resolved proposals as a copy-pasteable `aliases` dict for `data/institution_aliases.json`."""
    out: dict[str, dict] = {}
    for item in suggestions:
        prop = item.get("proposal")
        if not prop or not prop.get("ror"):
            continue
        entry: dict[str, str] = {"ror": prop["ror"]}
        if prop.get("inst_id"):
            entry["inst_id"] = prop["inst_id"]
        if prop.get("name"):
            entry["name"] = prop["name"]
        out[item["key"]] = entry
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--top", type=int, default=50, help="Maximum unmatched organization segments to report (default: 50)")
    ap.add_argument("--min-count", type=int, default=3, help="Minimum unmatched authorship count (default: 3)")
    ap.add_argument("--wikidata", action="store_true", help="Query CC0 Wikidata SPARQL for segments missing from local ROR dump")
    ap.add_argument("--json", action="store_true", help="Print resolved proposals as JSON ready for data/institution_aliases.json")
    ap.add_argument("--db", default=STAGING_DB_PATH, help="Path to staging.db (default: STAGING_DB_PATH)")
    args = ap.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(message)s")
    with open_readonly(args.db) as conn:
        learn_location_names(conn)
        suggestions = suggest_aliases(conn, top=args.top, min_count=args.min_count, use_wikidata=args.wikidata)

    if args.json:
        print(json.dumps({"aliases": format_json_suggestions(suggestions)}, indent=2, ensure_ascii=False))
        return 0

    if not suggestions:
        print(f"No unmatched affiliation segments with count >= {args.min_count}.")
        return 0

    resolved = sum(1 for s in suggestions if s.get("proposal"))
    print(f"Top {len(suggestions)} unmatched affiliation segment(s) (count >= {args.min_count}; {resolved} auto-proposed):\n")
    for item in suggestions:
        prop = item.get("proposal")
        hint = f" [{item['location_hint']}]" if item.get("location_hint") else ""
        if prop:
            inst_part = f" inst_id={prop['inst_id']}" if prop.get("inst_id") else ""
            print(f"  {item['count']:>4}x  {item['key']!r}{hint}  -> ROR:{prop['ror']} ({prop.get('name') or ''}{inst_part}) [{prop['source']}]")
        else:
            print(f"  {item['count']:>4}x  {item['key']!r}{hint}  -> (no automatic match)  e.g. {item['sample'][:90]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
