#!/usr/bin/env python3
"""Merge authors and institutions on staging.db: every run starts from the raw data (pipeline/stages/reset.py), reads the
duplicate papers `make dedupe` set aside, and decides everything again."""
import json
import os
from pipeline.db.connection import analyze_and_optimize, init_cache_db, init_db, init_reference_db, open_staging
from pipeline.core.logger import setup_pipeline_logger
from pipeline.core.audit import AUDIT_FILE, _audit, start_audit
from pipeline.core.extra_evidence import add_extra_evidence
from pipeline.core.institutions import learn_location_names
from pipeline.core.scoring_config import MERGE_THRESHOLD
from pipeline.stages.institution_clustering import (
    collapse_paper_local_institutions,
    collapse_redundant_ror_shells,
    fix_location_contradictions,
    merge_global_institutions_fuzzy,
)
from pipeline.stages.pairwise_scoring import (
    _build_author_records,
    fit_fellegi_sunter_model,
    purge_swapped_orcids,
    rescue_anonymous_orcid_authors,
    run_two_pass_merges,
)
import pipeline.stages.apply_merges as apply_merges
import pipeline.stages.ror_enrichment as ror_enrich
import pipeline.stages.ror_gravity as ror_int
from pipeline.stages.affiliations import (
    quarantine_exploded_affiliations,
    locate_unregistered_institutions,
    recover_affiliations,
    recover_secondary_affiliations,
)
from pipeline.stages.reset import reset_decisions

logger = setup_pipeline_logger("merge", "merge.log")

script_dir = os.path.dirname(os.path.abspath(__file__))
MERGES_FILE = os.path.join(script_dir, "../../data/merges.json")

def apply_manual_overrides() -> tuple[dict, dict]:
    """Apply author/institution pairs from merges.json.  These always win."""
    if not os.path.exists(MERGES_FILE):
        return {}, {}
    with open(MERGES_FILE, "r", encoding="utf-8") as f:
        data = json.load(f)

    auth_merges = {}
    inst_merges = {}

    for bad, good in data.get("authors", {}).items():
        logger.debug(f"    [Manual Override] Author:       {bad} → {good}")
        auth_merges[bad] = good
        _audit({"action": "manual-author", "id_keep": good, "id_merge": bad})

    for bad, good in data.get("institutions", {}).items():
        logger.debug(f"    [Manual Override] Institution:  {bad} → {good}")
        inst_merges[bad] = good
        _audit({"action": "manual-institution", "id_keep": good, "id_merge": bad})
        
    return auth_merges, inst_merges

# ══════════════════════════════════════════════════════════════════════════════
# MAIN ORCHESTRATOR
# ══════════════════════════════════════════════════════════════════════════════

def _banner(text: str) -> None:
    w = 60
    logger.info(f"\n{'═' * w}")
    logger.info(f"  {text}")
    logger.info(f"{'═' * w}")

def _step(label: str, result, unit: str = "") -> None:
    n = result if isinstance(result, int) else sum(result)
    tag = f"  {n} {unit}" if unit else f"  {result}"
    logger.info(f"  ✓  {label:<42}  {tag}")

def main() -> None:
    init_db()
    init_cache_db()
    init_reference_db()

    _banner("Data Cleaning & Entity Resolution Pipeline")

    # Every run decides from the raw data alone (pipeline/stages/reset.py).
    start_audit()
    for label, n in reset_decisions().items():
        _step(label.capitalize(), n, "row(s)")

    # Papers OpenAlex holds twice under one DOI (or arXiv ID / title+authors): `make dedupe` keeps one copy.
    with open_staging() as conn:
        kept_dups = conn.execute("SELECT COUNT(*) FROM duplicate_papers").fetchone()[0]
    _step("Duplicate papers set aside (make dedupe)", kept_dups, "paper(s)")

    # Quarantine oversized OpenAlex affiliation lists (>15 institutions on one author-paper row).
    _step("Oversized affiliations quarantined", quarantine_exploded_affiliations(), "author-paper row(s)")

    logger.info("\n  STAGE: Institution Consolidation\n")

    corrections = ror_enrich.enrich_missing_locations()
    _step("Missing Location Enrichment", corrections, "institution(s) resolved")

    # Consolidate duplicate ROR rows BEFORE affiliation recovery so known_strings() pools canonical IDs.
    same_ror_merges = ror_enrich.merge_same_ror_institutions()
    apply_merges.apply_inst_merges(same_ror_merges)
    _step("Same-ROR institution merges", len(same_ror_merges), "institution(s) merged")

    location_fixes = ror_enrich.reconcile_ror_locations()
    _step("ROR location reconciliation", location_fixes, "institution(s) updated")

    successor_merges = ror_enrich.merge_inactive_ror_successors()
    apply_merges.apply_inst_merges(successor_merges)
    _step("Inactive ROR successor merges", len(successor_merges), "institution(s) merged")

    # The location names printed affiliations use, learned from rows whose institution location comes from ROR (so
    # after the reconciliation above); every step below that reads a printed location uses them.
    with open_staging() as conn:
        names = learn_location_names(conn)
    if "learned" in names:
        _step("Location names learned from the corpus", names["learned"], "alias(es)")
        logger.info(f"     {names['standard']:,} standard names kept, {names['dropped']:,} dropped as contradicted, "
                    f"{names['places']:,} place names from ROR ({names['rows']:,} rows, {names['locations']:,} locations)")
    else:
        logger.info(f"  Location names: only {names['rows']:,} usable rows, so the standard table is used")

    # Institutions for author rows OpenAlex left without one (plus quarantined oversized-row recovery).
    recovered = recover_affiliations()
    _step("Affiliations recovered", recovered.get("rows recovered", 0), "author row(s)")
    if recovered.get("anomalous rows recovered"):
        _step("Quarantined oversized rows recovered", recovered["anomalous rows recovered"], "author row(s)")
    # Institutions no source places (curated aliases) take the location their printed affiliations name.
    _step("Located from printed affiliations", locate_unregistered_institutions(), "institution(s) changed")

    # 0. Systemic Location-Contradiction Correction (fixes wrong-location OpenAlex links before gravity)
    location_contradictions = fix_location_contradictions()
    apply_merges.apply_paper_local_merges(location_contradictions)
    _step("Location-contradiction corrections", len(location_contradictions), "correction(s)")

    # 1. Author Gravity Correction
    author_inst_merges = ror_int.run_ror_phases()
    apply_merges.apply_author_inst_merges(author_inst_merges)
    _step("Author Gravity Correction (ROR cross-location)", len(author_inst_merges), "correction(s)")
    
    fallback_author_merges = ror_int.correct_author_gravity_fallback()
    apply_merges.apply_author_inst_merges(fallback_author_merges)
    _step("Fallback Author Gravity Correction", len(fallback_author_merges), "correction(s)")

    # 2. Paper-Local Collapse & Single-String Redundant ROR Shell Collapse (before fuzzy merges alter canonical_inst_id)
    paper_local_inst = collapse_paper_local_institutions()
    apply_merges.apply_paper_local_merges(paper_local_inst)
    _step("Paper-local institution collapse", len(paper_local_inst), "correction(s)")

    shell_collapses = collapse_redundant_ror_shells()
    apply_merges.apply_paper_local_merges(shell_collapses)
    _step("Redundant 3-level ROR shells collapsed", len(shell_collapses), "correction(s)")

    # 3. Global Institution Merges
    fallback_global_merges = merge_global_institutions_fuzzy()
    apply_merges.apply_inst_merges(fallback_global_merges)
    _step("Global Inst Merge (Fuzzy)", len(fallback_global_merges), "correction(s)")

    # 4. Secondary affiliations (runs AFTER canonical_inst_id is finalized so canonical duplicates are skipped)
    sec_recovered = recover_secondary_affiliations()
    _step("Secondary affiliations recovered", sec_recovered.get("secondary rows recovered", 0), "author row(s)")
    _step("Located from printed affiliations", locate_unregistered_institutions(), "institution(s) changed")

    logger.info("\n  STAGE: Evidence Collection & Two-Pass Author Disambiguation\n")
    cleared_orcids = purge_swapped_orcids()
    _step("Conflicting ORCIDs cleared", cleared_orcids, "author(s)")

    rescued = rescue_anonymous_orcid_authors()
    _step("Anonymous ORCID authors rescued", rescued, "author(s)")

    logger.info("    [Evidence] Analyzing author pairs and computing Fellegi-Sunter LLR scores (2-pass)...")
    authors = _build_author_records()
    llr_model = fit_fellegi_sunter_model(authors)
    if llr_model:
        logger.info(
            f"  ✓  Fellegi-Sunter LLR model calibrated: {llr_model['n_pos']:,} pos / {llr_model['n_neg']:,} neg "
            f"(tau_llr={llr_model['tau_llr']:+.2f}, OOF F0.5={llr_model['oof_f05']:.3f})"
        )

    extra_logged = False
    def _apply_extra(graph, recs):
        nonlocal extra_logged
        results = add_extra_evidence(graph, recs)
        if not extra_logged:
            for label, count, detail in results:
                _step(label, count, detail) if count is not None else logger.info(f"  -  {label:<45} skipped ({detail})")
            extra_logged = True

    author_merges, refused, G = run_two_pass_merges(
        authors, extra_evidence_fn=_apply_extra, audit=True, model=llr_model,
    )

    edges_above = sum(1 for u, v, d in G.edges(data=True) if d.get('weight', 0) >= MERGE_THRESHOLD)
    edges_below = G.number_of_edges() - edges_above
    logger.info(f"  ✓  Candidate pairs scored (pass 2): {G.number_of_edges():,}  "
          f"(≥threshold: {edges_above}, below: {edges_below})")

    logger.info("\n  STAGE: Decision & Commit\n")

    apply_merges.apply_author_merges(author_merges)
    _step("Scored merges applied", len(author_merges), "merge(s)")
    _step("Joins refused", sum(refused.values()),
          "(" + ", ".join(f"{n:,} {why}" for why, n in sorted(refused.items())) + ")")

    manual_a_merges, manual_i_merges = apply_manual_overrides()
    apply_merges.apply_author_merges(manual_a_merges, flatten=True)
    apply_merges.apply_inst_merges(manual_i_merges, flatten=True)
    _step("Manual overrides", len(manual_a_merges) + len(manual_i_merges), f"({len(manual_a_merges)} authors, {len(manual_i_merges)} institutions)")

    # Post-merge ROR gravity pass: now that canonical_author_id is populated, consolidate
    # cross-location twin misattributions that were previously split across OpenAlex author IDs.
    post_ror_gravity = ror_int.run_ror_phases()
    apply_merges.apply_author_inst_merges(post_ror_gravity)
    _step("Post-merge Author Gravity (ROR)", len(post_ror_gravity), "correction(s)")

    post_fallback_gravity = ror_int.correct_author_gravity_fallback()
    apply_merges.apply_author_inst_merges(post_fallback_gravity)
    _step("Post-merge Fallback Gravity", len(post_fallback_gravity), "correction(s)")

    with open_staging() as conn:
        analyze_and_optimize(conn)
    logger.info(f"  ✓  {'Staging query stats refreshed':<42}    ANALYZE + PRAGMA optimize")

    _banner(f"Done  |  audit → {AUDIT_FILE}")

if __name__ == "__main__":
    main()
