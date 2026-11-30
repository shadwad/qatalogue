#!/usr/bin/env python3
"""
Draw a reproducible venue-stratified random audit sample of broad-scope staged papers not yet in
data/topics/answer_key.json, ready to label (in_scope, labels, platforms, note) for training and
auditing the paper-level QIST scope gate across all broad-scope venues.

Usage
  PYTHONPATH=. ./.venv/bin/python3 pipeline/scripts/sample_scope_audit.py --per-venue 12 --out data/topics/scope_audit_batch.json
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from pathlib import Path

import numpy as np

from pipeline.core.paper_ids import PaperIds
from pipeline.core.scope import load_scope
from pipeline.core.text import best_abstract, clean_title
from pipeline.db.connection import STAGING_DB_PATH, open_readonly

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_KEY = ROOT / "data" / "topics" / "answer_key.json"
DEFAULT_OUT = ROOT / "data" / "topics" / "scope_audit_batch.json"


def sample_general_venues(
    db_path: Path,
    key_path: Path,
    *,
    per_venue: int = 10,
    seed: int = 42,
    venues: set[str] | None = None,
    why_sampled: str = "random",
    batch_set: str = "scope_audit_v1",
) -> list[dict]:
    """Return stratified random stub entries for broad-scope research papers absent from answer_key.json."""
    scope = load_scope()
    general_ids = {v.openalex_id for v in scope.venues if v.requires_topic_filter}
    if venues:
        wanted = {s.strip().lower() for s in venues}
        general_ids = {
            v.openalex_id for v in scope.venues
            if v.requires_topic_filter and (v.name.lower() in wanted or v.openalex_id.lower() in wanted)
        }

    with open_readonly(db_path) as conn:
        ids = PaperIds(conn)
        existing: set[str] = set()
        if key_path.exists():
            raw_key = json.loads(key_path.read_text(encoding="utf-8"))
            for p in raw_key.get("papers") or []:
                resolved = ids.resolve(p.get("paper_id"), p.get("doi"))
                if resolved:
                    existing.add(resolved)
                if p.get("paper_id"):
                    existing.add(p["paper_id"])

        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        where = [
            f"{scope.papers_sql('p')}",
            "p.paper_id NOT IN (SELECT paper_id FROM duplicate_papers)",
        ]
        if "paper_classes" in tables:
            where.append("p.paper_id NOT IN (SELECT paper_id FROM paper_classes WHERE is_research = 0)")
        rows = conn.execute(
            f"""
            SELECT p.paper_id, p.doi, p.title, p.year, p.venue_id, p.venue_name,
                   t.topics_detail, t.arxiv_primary, t.arxiv_categories,
                   t.abstract_openalex, t.arxiv_abstract, t.abstract_crossref, t.abstract_fallback
            FROM papers_effective p
            LEFT JOIN paper_text_effective t USING (paper_id)
            WHERE {' AND '.join(where)}
            ORDER BY p.paper_id
            """
        ).fetchall()

    by_venue: dict[str, list[dict]] = defaultdict(list)
    for pid, doi, title, year, vid, vname, td, ax_prim, ax_cats, ab_oa, ab_ax, ab_cr, ab_fb in rows:
        if vid not in general_ids or pid in existing:
            continue
        topics = []
        if td:
            try:
                topics = [f"{t.get('id', '').split('/')[-1]}:{t.get('name', '')}" for t in json.loads(td)[:3]]
            except (TypeError, ValueError):
                topics = []
        cats = []
        if ax_cats:
            try:
                cats = json.loads(ax_cats)
            except (TypeError, ValueError):
                cats = []
        if ax_prim and ax_prim not in cats:
            cats = [ax_prim, *cats]
        abstract = best_abstract(ab_oa, ab_ax, ab_cr, ab_fb)
        by_venue[vname or vid].append({
            "paper_id": pid,
            "doi": doi,
            "title": clean_title(title),
            "year": year,
            "venue": vname,
            "openalex_topics": topics,
            "arxiv": cats,
            "abstract_preview": (abstract or "")[:400],
            "set": batch_set,
            "why_sampled": why_sampled,
            "in_scope": None,
            "labels": [],
            "platforms": [],
            "note": "",
        })

    rng = np.random.default_rng(seed)
    sampled: list[dict] = []
    for vname in sorted(by_venue):
        pool = by_venue[vname]
        take = min(int(per_venue), len(pool))
        if take <= 0:
            continue
        chosen_idx = sorted(rng.choice(len(pool), size=take, replace=False).tolist())
        sampled.extend(pool[i] for i in chosen_idx)
    return sampled


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db", default=STAGING_DB_PATH)
    ap.add_argument("--key", default=str(DEFAULT_KEY))
    ap.add_argument("--out", default=str(DEFAULT_OUT))
    ap.add_argument("--per-venue", type=int, default=8, help="max papers sampled per broad-scope venue")
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--venues", help="optional comma-separated subset of venue names or OpenAlex IDs")
    ap.add_argument("--why-sampled", default="random", choices=("random", "scope_boundary"))
    ap.add_argument("--set", dest="batch_set", default="scope_audit_v1")
    args = ap.parse_args(argv)

    venue_filter = {s.strip() for s in args.venues.split(",") if s.strip()} if args.venues else None
    batch = sample_general_venues(
        Path(args.db),
        Path(args.key),
        per_venue=args.per_venue,
        seed=args.seed,
        venues=venue_filter,
        why_sampled=args.why_sampled,
        batch_set=args.batch_set,
    )
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "_doc": "Fill in boolean in_scope (and labels/platforms/note for in-scope papers), then merge into data/topics/answer_key.json.",
        "count": len(batch),
        "papers": batch,
    }
    out.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"Sampled {len(batch)} broad-scope papers -> {out}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
