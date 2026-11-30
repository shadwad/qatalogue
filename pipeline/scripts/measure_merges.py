#!/usr/bin/env python3
"""
Leak-free benchmark for author disambiguation using masked ORCIDs.

Plugs all three sources of evaluation leakage:
  1. Masks ORCIDs *before* loading `AuthorRecord`s so masked records receive neither `orcid_latin_name`
     nor cached ORCID `/employments` RORs.
  2. Excludes masked records from `_add_orcid_works_verified_edges()` so sibling records cannot leak
     ORCID `/works` DOIs onto masked records.
  3. Ignores post-merge `authorships.corrected_institution_id` written by post-merge ROR gravity.

Reports B³ (B-cubed) P/R/F1, entity-aligned CEAF (φ4) P/R/F1, split/lump error rates, stratified
slices (common vs rare surnames, initials-only vs full names, career moves), and an independent
held-out ORCID `/works` dual-ORCID audit (no circular "adjusted precision").

Usage
  python pipeline/scripts/measure_merges.py [--hide 0.5] [--seed 1] [--old] [--extra] [--single-pass] [--fit-llr]
"""
from __future__ import annotations

import argparse
import logging
import random
from collections import Counter, defaultdict
from itertools import combinations

import networkx as nx

from pipeline.clients import orcid_client
from pipeline.core.disambiguation import is_initials
from pipeline.core.placeholders import is_consortium_name, is_placeholder_name
from pipeline.core.scoring_config import COMMON_SURNAME_MIN_DF, MERGE_THRESHOLD
from pipeline.db.connection import open_readonly
from pipeline.stages.pairwise_scoring import (
    _build_author_records,
    apply_scored_merges,
    collect_pairwise_evidence,
    fit_fellegi_sunter_model,
    run_two_pass_merges,
)


def connected_components(G) -> dict[str, str]:
    """Baseline rule: every chain of edges above the threshold is one person."""
    H = G.edge_subgraph([(u, v) for u, v, d in G.edges(data=True) if d.get('weight', 0) >= MERGE_THRESHOLD])
    out = {}
    for comp in nx.connected_components(H):
        root = min(comp, key=lambda x: (len(x), x))
        for node in comp:
            out[node] = root
    return out


def score(person_of: dict[str, str], truth: dict[str, str], hidden: set[str]) -> dict:
    """Pair counts over records with a known ORCID where at least one of the two had it hidden."""
    def person(a):
        return person_of.get(a, a)
    by_orcid = defaultdict(list)
    for a, o in truth.items():
        by_orcid[o].append(a)
    same = same_merged = 0
    for recs in by_orcid.values():
        for a, b in combinations(recs, 2):
            if a in hidden or b in hidden:
                same += 1
                same_merged += person(a) == person(b)
    groups = defaultdict(list)
    for a in truth:
        groups[person(a)].append(a)
    merged = merged_same = 0
    for recs in groups.values():
        for a, b in combinations(recs, 2):
            if a in hidden or b in hidden:
                merged += 1
                merged_same += truth[a] == truth[b]
    return {'recall': same_merged / same if same else 0.0, 'precision': merged_same / merged if merged else 1.0,
            'same_pairs': same, 'merged_pairs': merged, 'wrong_pairs': merged - merged_same}


def b_cubed(
    person_of: dict[str, str],
    truth: dict[str, str],
    eval_ids: set[str] | None = None,
) -> dict[str, float]:
    """Bagga & Baldwin (1998) B³ precision, recall, and F1 weighting every evaluated record equally."""
    ids = [a for a in truth if eval_ids is None or a in eval_ids]
    if not ids:
        return {'precision': 1.0, 'recall': 1.0, 'f1': 1.0, 'n': 0}

    pred_clusters: dict[str, set[str]] = defaultdict(set)
    true_clusters: dict[str, set[str]] = defaultdict(set)
    for a, oid in truth.items():
        pred_clusters[person_of.get(a, a)].add(a)
        true_clusters[oid].add(a)

    p_sum = 0.0
    r_sum = 0.0
    for a in ids:
        c = pred_clusters[person_of.get(a, a)]
        t = true_clusters[truth[a]]
        inter = len(c & t)
        p_sum += inter / float(len(c))
        r_sum += inter / float(len(t))
    n = float(len(ids))
    p = p_sum / n
    r = r_sum / n
    f1 = (2.0 * p * r / (p + r)) if (p + r) else 0.0
    return {'precision': p, 'recall': r, 'f1': f1, 'n': len(ids)}


def ceaf_metrics(person_of: dict[str, str], truth: dict[str, str]) -> dict[str, float]:
    """Luo (2005) entity-based CEAF (φ4) precision, recall, and F1 via exact max-weight bipartite matching."""
    if not truth:
        return {'precision': 1.0, 'recall': 1.0, 'f1': 1.0}

    pred_clusters: dict[str, set[str]] = defaultdict(set)
    true_clusters: dict[str, set[str]] = defaultdict(set)
    for a, oid in truth.items():
        pred_clusters[person_of.get(a, a)].add(a)
        true_clusters[oid].add(a)

    # Build sparse bipartite overlap graph between predicted clusters ("P:...") and true ORCIDs ("T:...").
    B = nx.Graph()
    for p_id, c_set in pred_clusters.items():
        overlap_counts: Counter = Counter(truth[a] for a in c_set)
        for t_id, inter in overlap_counts.items():
            phi4 = (2.0 * inter) / float(len(c_set) + len(true_clusters[t_id]))
            B.add_edge(("P", p_id), ("T", t_id), weight=phi4)

    phi_total = 0.0
    for comp in nx.connected_components(B):
        if len(comp) == 2:
            u, v = tuple(comp)
            phi_total += float(B[u][v]["weight"])
        else:
            sub = B.subgraph(comp)
            matching = nx.max_weight_matching(sub, maxcardinality=False)
            for u, v in matching:
                phi_total += float(sub[u][v]["weight"])

    p = phi_total / float(len(pred_clusters))
    r = phi_total / float(len(true_clusters))
    f1 = (2.0 * p * r / (p + r)) if (p + r) else 0.0
    return {'precision': p, 'recall': r, 'f1': f1}


def split_lump_metrics(person_of: dict[str, str], truth: dict[str, str]) -> dict[str, float]:
    """Compute entity split rate (true multi-record ORCIDs fragmented) and cluster lump rate (clusters mixing ORCIDs)."""
    true_to_preds: dict[str, set[str]] = defaultdict(set)
    true_counts: Counter = Counter()
    pred_to_trues: dict[str, set[str]] = defaultdict(set)
    pred_counts: Counter = Counter()
    for a, oid in truth.items():
        p = person_of.get(a, a)
        true_to_preds[oid].add(p)
        true_counts[oid] += 1
        pred_to_trues[p].add(oid)
        pred_counts[p] += 1

    multi_true = [oid for oid, cnt in true_counts.items() if cnt >= 2]
    split_entities = sum(1 for oid in multi_true if len(true_to_preds[oid]) >= 2)
    multi_pred = [p for p, cnt in pred_counts.items() if cnt >= 2]
    lumped_clusters = sum(1 for p in multi_pred if len(pred_to_trues[p]) >= 2)
    return {
        'split_rate': split_entities / float(len(multi_true)) if multi_true else 0.0,
        'lump_rate': lumped_clusters / float(len(multi_pred)) if multi_pred else 0.0,
        'multi_record_orcids': len(multi_true),
        'split_orcids': split_entities,
        'multi_record_clusters': len(multi_pred),
        'lumped_clusters': lumped_clusters,
    }


def stratified_b_cubed(
    person_of: dict[str, str],
    truth: dict[str, str],
    hidden: set[str],
    authors: list,
) -> dict[str, dict[str, float]]:
    """Evaluate B³ on hidden records across common/rare surnames, initials-only/full names, and career moves."""
    records = {a.id: a for a in authors}
    surname_df: Counter = Counter()
    for a in authors:
        if a.name_parts:
            surname_df[a.name_parts[-1]] += 1

    by_orcid: dict[str, list[str]] = defaultdict(list)
    for aid, oid in truth.items():
        by_orcid[oid].append(aid)

    slices: dict[str, set[str]] = {
        'all_hidden': set(hidden),
        'common_surnames': set(),
        'rare_surnames': set(),
        'initials_only': set(),
        'full_names': set(),
        'career_moves': set(),
    }
    for aid in hidden:
        rec = records.get(aid)
        if not rec or not rec.name_parts:
            continue
        fam = rec.name_parts[-1]
        if surname_df.get(fam, 0) >= COMMON_SURNAME_MIN_DF:
            slices['common_surnames'].add(aid)
        else:
            slices['rare_surnames'].add(aid)
        given = rec.name_parts[:-1]
        if not given or is_initials(given):
            slices['initials_only'].add(aid)
        else:
            slices['full_names'].add(aid)
        siblings = [s for s in by_orcid[truth[aid]] if s != aid]
        if siblings and rec.inst_ids:
            sib_insts = set()
            for s in siblings:
                sr = records.get(s)
                if sr:
                    sib_insts.update(sr.inst_ids)
            if sib_insts and rec.inst_ids.isdisjoint(sib_insts):
                slices['career_moves'].add(aid)

    return {name: b_cubed(person_of, truth, eval_ids=ids) for name, ids in slices.items()}


def analyze_merges(
    person_of: dict[str, str],
    truth: dict[str, str],
    hidden: set[str],
    authors: list,
    G: nx.Graph,
) -> dict:
    """Break down mismatched-ORCID pairs with an independent held-out ORCID `/works` dual-ORCID check."""
    records = {a.id: a for a in authors}
    coauthor_df: Counter = Counter()
    for a in authors:
        for c in a.coauthors:
            coauthor_df[c] += 1

    cached_works = orcid_client.load_cached_orcid_payloads()["works"]
    works_cache: dict[str, set[str]] = {}

    def _works_ids(oid: str) -> set[str]:
        norm = orcid_client.normalize_orcid(oid) or oid
        if norm not in works_cache:
            w = cached_works.get(norm)
            if w:
                ids = orcid_client.extract_work_identifiers(w)
                works_cache[norm] = ids["dois"] | {f"arxiv:{ax}" for ax in ids["arxiv_ids"]}
            else:
                works_cache[norm] = set()
        return works_cache[norm]

    def person(a: str) -> str:
        return person_of.get(a, a)

    groups: dict[str, list[str]] = defaultdict(list)
    for a in truth:
        groups[person(a)].append(a)

    snowballed: list[tuple[int, str, str]] = []
    breakdown: Counter = Counter()
    works_confirmed_dual = 0
    for root, recs in groups.items():
        distinct_orcids = {truth[a] for a in recs}
        if len(distinct_orcids) >= 3:
            root_name = records[root].name if root in records else root
            snowballed.append((len(distinct_orcids), root_name, root))
        for a, b in combinations(recs, 2):
            if not (a in hidden or b in hidden):
                continue
            if truth[a] == truth[b]:
                continue
            if _works_ids(truth[a]) & _works_ids(truth[b]):
                works_confirmed_dual += 1
            ra, rb = records.get(a), records.get(b)
            shared_c = (ra.coauthors & rb.coauthors) if (ra and rb) else set()
            non_hub_c = [c for c in shared_c if coauthor_df.get(c, 1) <= 200]
            shared_i = (ra.inst_ids & rb.inst_ids) if (ra and rb) else set()
            shared_r = (ra.raw_affils & rb.raw_affils) if (ra and rb) else set()
            has_direct = G.has_edge(a, b) and G[a][b].get('weight', 0) >= MERGE_THRESHOLD
            if non_hub_c and (shared_i or shared_r):
                if len(distinct_orcids) <= 2:
                    breakdown['likely_dual_orcid'] += 1
                else:
                    breakdown['multi_orcid_coauth_inst'] += 1
            elif shared_c:
                breakdown['coauthor_only_diff_orcid'] += 1
            elif has_direct:
                reasons = set(G[a][b].get('reasons') or ())
                if 'self_citation' in reasons or 'bib_coupling' in reasons:
                    breakdown['direct_no_coauth_bib'] += 1
                elif 'shared_raw_affil' in reasons:
                    breakdown['direct_no_coauth_raw_affil'] += 1
                elif 'shared_inst' in reasons:
                    breakdown['direct_no_coauth_inst_emb'] += 1
                else:
                    breakdown['direct_no_coauth_emb_only'] += 1
            else:
                breakdown['transitive_no_direct_edge'] += 1

    snowballed.sort(key=lambda x: (-x[0], x[1], x[2]))
    no_coauth_fps = (
        breakdown['direct_no_coauth_inst_emb']
        + breakdown['direct_no_coauth_raw_affil']
        + breakdown['direct_no_coauth_emb_only']
        + breakdown['direct_no_coauth_bib']
        + breakdown['transitive_no_direct_edge']
    )
    return {
        'snowballed_clusters': len(snowballed),
        'worst_snowballed': snowballed[:8],
        'breakdown': dict(breakdown),
        'likely_dual_orcid': breakdown['likely_dual_orcid'],
        'verified_dual_orcid_works': works_confirmed_dual,
        'no_coauth_or_transitive_fps': no_coauth_fps,
    }


def _load_ground_truth_orcids() -> dict[str, str]:
    """Read raw author_id -> orcid ground truth from staging before building features (excluding cleared/placeholders)."""
    from pipeline.db.connection import STAGING_DB_PATH
    truth: dict[str, str] = {}
    with open_readonly(STAGING_DB_PATH) as conn:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        cleared = (
            {r[0] for r in conn.execute("SELECT author_id FROM cleared_orcids")}
            if "cleared_orcids" in tables else set()
        )
        for aid, name, oid in conn.execute(
            "SELECT author_id, name, orcid FROM authors WHERE orcid IS NOT NULL AND orcid <> ''"
        ):
            if aid in cleared or is_placeholder_name(name) or is_consortium_name(name):
                continue
            truth[aid] = oid
    return truth


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--hide', type=float, default=0.5, help='share of ORCID records whose ORCID is hidden')
    ap.add_argument('--seed', type=int, default=1)
    ap.add_argument('--old', action='store_true')
    ap.add_argument('--extra', action='store_true')
    ap.add_argument('--single-pass', action='store_true')
    ap.add_argument('--fit-llr', action='store_true', help='fit empirical Fellegi-Sunter LLR on unmasked ORCIDs only')
    args = ap.parse_args()
    logging.disable(logging.INFO)

    # Mask ORCIDs BEFORE building AuthorRecords so no ORCID-derived names, employments, works,
    # or post-merge gravity corrections leak into the evaluation.
    truth = _load_ground_truth_orcids()
    rng = random.Random(args.seed)
    hidden = {a for a in sorted(truth) if rng.random() < args.hide}
    authors = _build_author_records(use_canonical=False, mask_orcids=hidden, ignore_corrected_insts=True)

    llr_model = None
    if args.fit_llr:
        llr_model = fit_fellegi_sunter_model(authors, seed=args.seed)
        if llr_model:
            print(f"fitted Fellegi-Sunter LLR on unmasked ORCIDs: {llr_model['n_pos']:,} pos, "
                  f"{llr_model['n_neg']:,} neg, tau_llr={llr_model['tau_llr']:+.2f}, OOF F0.5={llr_model['oof_f05']:.3f}")

    extra_fn = None
    if args.extra:
        from pipeline.core.extra_evidence import add_extra_evidence
        extra_fn = add_extra_evidence

    if args.single_pass:
        G = collect_pairwise_evidence(authors, model=llr_model, include_orcid_works=True, exclude_orcid_works_ids=hidden)
        if extra_fn:
            extra_fn(G, authors)
        merges, refused = apply_scored_merges(G, authors, audit=False)
    else:
        merges, refused, G = run_two_pass_merges(
            authors,
            extra_evidence_fn=extra_fn,
            audit=False,
            model=llr_model,
            include_orcid_works=True,
            exclude_orcid_works_ids=hidden,
        )

    new = score(merges, truth, hidden)
    b3_hidden = b_cubed(merges, truth, eval_ids=hidden)
    b3_all = b_cubed(merges, truth)
    ceaf = ceaf_metrics(merges, truth)
    sl = split_lump_metrics(merges, truth)
    slices = stratified_b_cubed(merges, truth, hidden, authors)
    diag = analyze_merges(merges, truth, hidden, authors, G)
    shared = sum(1 for n in Counter(truth.values()).values() if n > 1)

    print(f"{len(truth):,} records with an ORCID, {len(hidden):,} hidden (leak-free); {shared:,} ORCIDs on 2+ records")
    print(f"B3 (hidden):   P={b3_hidden['precision']:.3f}  R={b3_hidden['recall']:.3f}  F1={b3_hidden['f1']:.3f}  "
          f"(all truth: F1={b3_all['f1']:.3f})")
    print(f"CEAF (phi4):   P={ceaf['precision']:.3f}  R={ceaf['recall']:.3f}  F1={ceaf['f1']:.3f}")
    print(f"Split / Lump:  split={sl['split_rate']:.3f} ({sl['split_orcids']:,}/{sl['multi_record_orcids']:,}), "
          f"lump={sl['lump_rate']:.3f} ({sl['lumped_clusters']:,}/{sl['multi_record_clusters']:,})")
    print(f"Pairwise:      recall {new['recall']:.3f} ({new['same_pairs']:,} same-ORCID pairs), "
          f"precision {new['precision']:.3f} ({new['wrong_pairs']:,} mismatched of {new['merged_pairs']:,} merged; "
          f"{diag['verified_dual_orcid_works']:,} independently confirmed dual-ORCID via held-out /works)")
    print("Stratified B3 (hidden):")
    for label in ('common_surnames', 'rare_surnames', 'initials_only', 'full_names', 'career_moves'):
        s = slices[label]
        if s['n']:
            print(f"  {label:<16} n={s['n']:>5,}  P={s['precision']:.3f}  R={s['recall']:.3f}  F1={s['f1']:.3f}")
    if diag['breakdown']:
        parts = ", ".join(f"{k}={v:,}" for k, v in sorted(diag['breakdown'].items(), key=lambda x: -x[1]))
        print(f"mismatched breakdown:   {parts}")
    print(f"multi-ORCID (>=3) merged clusters: {diag['snowballed_clusters']:,}"
          + (f"  worst: {', '.join(f'{nm} ({n})' for n, nm, _ in diag['worst_snowballed'][:5])}"
             if diag['worst_snowballed'] else ""))
    if refused:
        ref_str = ", ".join(f"{k}={v:,}" for k, v in sorted(refused.items(), key=lambda x: -x[1]))
        print(f"joins refused:          {ref_str}")
    if args.old:
        old_m = connected_components(G)
        old = score(old_m, truth, hidden)
        old_b3 = b_cubed(old_m, truth, eval_ids=hidden)
        print(f"connected components:   B3 F1={old_b3['f1']:.3f}, pairwise recall {old['recall']:.3f}, "
              f"precision {old['precision']:.3f} ({old['wrong_pairs']:,} wrong of {old['merged_pairs']:,} merged)")


if __name__ == '__main__':
    main()
