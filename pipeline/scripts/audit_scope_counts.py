#!/usr/bin/env python3
"""
Lightweight OpenAlex count audit for candidate global corpus_topics policies (Phase 0).

Queries only OpenAlex ``meta.count`` (``per-page=1``, zero database writes) across every
broad-scope venue in ``pipeline/config/scope.json`` to measure:
  1. Per-(venue, topic) counts under ``topics.id`` (any of 3 topics) vs ``primary_topic.id``.
  2. Exact deduplicated union counts (via inclusion-exclusion) per venue under candidate
     global topic policies:
       - All 8 topics matched on any topic (``topics.id``)
       - Two-precision all 8 (core ``T10020|T10682`` on ``topics.id``, other 6 on ``primary_topic.id``)
       - Two-precision without ``T10022`` (Semiconductor Quantum Structures and Devices)
       - Two-precision without ``T10022`` and ``T12612`` (Strong Light-Matter Interactions)

Usage
  PYTHONPATH=. ./.venv/bin/python3 pipeline/scripts/audit_scope_counts.py
  PYTHONPATH=. ./.venv/bin/python3 pipeline/scripts/audit_scope_counts.py --venues "Physical Review B,Applied Physics Letters"
"""
from __future__ import annotations

import argparse
import json
import sys
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path

from pipeline.clients.openalex_client import OpenAlexClient
from pipeline.core.scope import Scope, Venue, load_scope

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_REPORT = ROOT / "data" / "topics" / "scope_counts_report.md"


def count_url(venue: Venue, start_year: int, end_year: int, extra_filters: list[str]) -> str:
    """Build a minimal per-page=1 OpenAlex works count URL."""
    year_filter = f"publication_year:{start_year}" if start_year == end_year else f"publication_year:{start_year}-{end_year}"
    parts = [f"primary_location.source.id:{venue.openalex_id}", year_filter, "type:article|conference-paper", *extra_filters]
    query = urllib.parse.quote(",".join(parts), safe=":,|-")
    return f"https://api.openalex.org/works?filter={query}&select=id&per-page=1"


def fetch_count(client: OpenAlexClient, venue: Venue, start_year: int, end_year: int, extra_filters: list[str]) -> int:
    data = client.get_json(count_url(venue, start_year, end_year, extra_filters))
    if not data:
        return 0
    return int(data.get("meta", {}).get("count", 0))


def union_count(
    client: OpenAlexClient,
    venue: Venue,
    start_year: int,
    end_year: int,
    any_ids: list[str],
    primary_ids: list[str],
) -> int:
    """Exact |topics.id:ANY U primary_topic.id:PRIMARY| via inclusion-exclusion in <= 3 count queries."""
    any_clause = f"topics.id:{'|'.join(sorted(any_ids))}" if any_ids else ""
    prim_clause = f"primary_topic.id:{'|'.join(sorted(primary_ids))}" if primary_ids else ""
    if any_clause and not prim_clause:
        return fetch_count(client, venue, start_year, end_year, [any_clause])
    if prim_clause and not any_clause:
        return fetch_count(client, venue, start_year, end_year, [prim_clause])
    if not any_clause and not prim_clause:
        return fetch_count(client, venue, start_year, end_year, [])
    c_any = fetch_count(client, venue, start_year, end_year, [any_clause])
    c_prim = fetch_count(client, venue, start_year, end_year, [prim_clause])
    c_both = fetch_count(client, venue, start_year, end_year, [any_clause, prim_clause])
    return max(0, c_any + c_prim - c_both)


def audit_scope(
    client: OpenAlexClient,
    scope: Scope,
    venue_filter: set[str] | None = None,
) -> dict:
    """Collect per-venue candidate policy counts and per-topic any-vs-primary counts."""
    core_ids = list(scope.core_topic_ids) or [t.openalex_id for t in scope.corpus_topics]
    primary_ids = list(scope.primary_topic_ids)
    all_ids = [t.openalex_id for t in scope.corpus_topics]

    policies: list[tuple[str, str, list[str], list[str]]] = [
        ("all_any", "All topics (any)", all_ids, []),
        ("two_prec_all", "2-precision (all)", core_ids, primary_ids),
    ]
    if "T10022" in primary_ids:
        policies.append(("two_prec_no_t10022", "2-prec (−T10022)", core_ids, [t for t in primary_ids if t != "T10022"]))
    if "T10022" in primary_ids and "T12612" in primary_ids:
        policies.append((
            "two_prec_no_t10022_t12612",
            "2-prec (−T10022, −T12612)",
            core_ids,
            [t for t in primary_ids if t not in ("T10022", "T12612")],
        ))

    general_venues = [v for v in scope.venues if v.requires_topic_filter]
    if venue_filter:
        low = {name.strip().lower() for name in venue_filter}
        general_venues = [v for v in general_venues if v.name.lower() in low or v.openalex_id.lower() in low]

    venue_rows: list[dict] = []
    for idx, venue in enumerate(general_venues, 1):
        print(f"[{idx}/{len(general_venues)}] {venue.name} ({venue.openalex_id})…", flush=True)
        policy_counts = {}
        for key, _, p_any, p_prim in policies:
            policy_counts[key] = union_count(client, venue, scope.start_year, scope.end_year, p_any, p_prim)
        topic_counts = {}
        for t in scope.corpus_topics:
            c_any = fetch_count(client, venue, scope.start_year, scope.end_year, [f"topics.id:{t.openalex_id}"])
            c_prim = fetch_count(client, venue, scope.start_year, scope.end_year, [f"primary_topic.id:{t.openalex_id}"])
            topic_counts[t.openalex_id] = {"any": c_any, "primary": c_prim}
        venue_rows.append({
            "openalex_id": venue.openalex_id,
            "name": venue.name,
            "policies": policy_counts,
            "topics": topic_counts,
        })

    return {
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        "years": {"start": scope.start_year, "end": scope.end_year},
        "corpus_topics": [{"openalex_id": t.openalex_id, "name": t.name, "match": t.match} for t in scope.corpus_topics],
        "policies": [{"key": k, "label": lbl, "any": a, "primary": p} for k, lbl, a, p in policies],
        "venues": venue_rows,
    }


def format_report(audit: dict) -> str:
    policies = audit["policies"]
    topics = audit["corpus_topics"]
    venues = sorted(audit["venues"], key=lambda v: -v["policies"].get("two_prec_all", 0))

    lines = [
        "# OpenAlex Scope Count Audit",
        "",
        f"Generated {audit['generated_at']} for years **{audit['years']['start']}–{audit['years']['end']}** "
        f"({len(venues)} broad-scope venues).",
        "",
        "## Candidate global policy totals",
        "",
        "| Venue | " + " | ".join(p["label"] for p in policies) + " |",
        "|---|" + "|".join(["---:"] * len(policies)) + "|",
    ]
    totals = {p["key"]: 0 for p in policies}
    for v in venues:
        for p in policies:
            totals[p["key"]] += v["policies"][p["key"]]
        vals = " | ".join(f"{v['policies'][p['key']]:,}" for p in policies)
        lines.append(f"| {v['name']} | {vals} |")
    lines.append("| **Total** | " + " | ".join(f"**{totals[p['key']]:,}**" for p in policies) + " |")

    lines += [
        "",
        "## Per-topic breakdown (`primary` / `any` counts)",
        "",
        "| Venue | " + " | ".join(f"{t['openalex_id']} ({t['match']})" for t in topics) + " |",
        "|---|" + "|".join(["---:"] * len(topics)) + "|",
    ]
    topic_totals = {t["openalex_id"]: [0, 0] for t in topics}
    for v in venues:
        cells = []
        for t in topics:
            tc = v["topics"][t["openalex_id"]]
            topic_totals[t["openalex_id"]][0] += tc["primary"]
            topic_totals[t["openalex_id"]][1] += tc["any"]
            cells.append(f"{tc['primary']:,} / {tc['any']:,}")
        lines.append(f"| {v['name']} | " + " | ".join(cells) + " |")
    lines.append(
        "| **Total** | "
        + " | ".join(f"**{topic_totals[t['openalex_id']][0]:,} / {topic_totals[t['openalex_id']][1]:,}**" for t in topics)
        + " |"
    )
    lines += ["", "### Topic legend", ""]
    for t in topics:
        lines.append(f"- `{t['openalex_id']}` (`match={t['match']}`): {t['name']}")
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--scope", help="path to scope.json (default: pipeline/config/scope.json or SCOPE_PATH)")
    ap.add_argument("--out", default=str(DEFAULT_REPORT), help="output Markdown report path")
    ap.add_argument("--json", dest="json_out", help="optional machine-readable JSON output path")
    ap.add_argument("--venues", help="optional comma-separated subset of venue names or OpenAlex IDs")
    args = ap.parse_args(argv)

    scope = load_scope(Path(args.scope) if args.scope else None)
    venue_filter = {s.strip() for s in args.venues.split(",") if s.strip()} if args.venues else None
    client = OpenAlexClient()
    audit = audit_scope(client, scope, venue_filter=venue_filter)

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(format_report(audit), encoding="utf-8")
    print(f"Wrote {out_path}", flush=True)
    if args.json_out:
        jpath = Path(args.json_out)
        jpath.parent.mkdir(parents=True, exist_ok=True)
        jpath.write_text(json.dumps(audit, indent=2) + "\n", encoding="utf-8")
        print(f"Wrote {jpath}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
