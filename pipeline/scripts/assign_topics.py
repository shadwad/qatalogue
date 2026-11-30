#!/usr/bin/env python3
"""
Assign every paper its QIST serving-scope decision, curated topics/subtopics (several allowed, each with a calibrated
confidence), and hardware platforms.

Inputs
  data/staging.db              research papers that are not set-aside copies, with what their copies add
                               (paper_text_effective, paper_embeddings_effective)
  pipeline/config/scope.json   dedicated QIST venues vs. broad-scope venues and OpenAlex core/adjacent topics
  data/taxonomy.json           curated topics/subtopics: rules.keywords (regex), platform rules
  data/topics/answer_key.json  labelled papers: the non-random ones train the scorers, the random ones test them
  data/scope_overrides.json    optional hand-curated QIST scope overrides (in_scope true/false)
Outputs
  staging.db: paper_scope(paper_id, in_scope, p_scope, reason)
              paper_subtopics(paper_id, topic_id, subtopic_id, confidence, rank)
              paper_platforms(paper_id, platform_id, evidence)
  data/topics/embedding_geometry.json  All-but-the-Top centering parameters
  data/topics/assignment_model.json    learned scope-gate and two-stage weights, random intercepts, and thresholds
  data/topics/assignment_report.md     topic accuracy & calibration on held-out random papers, nested CV per-subtopic F1
  data/topics/scope_report.md          QIST scope-gate accuracy, per-venue keep rates, and borderline papers for review
The sidebar copy of the taxonomy (public/config/taxonomy.json) is written by finalize_build.py.

Usage
  python pipeline/scripts/assign_topics.py [--db data/staging.db] [--no-write] [--min-scope-recall 0.95]
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import time
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

import numpy as np

from pipeline.core import embedding
from pipeline.core.paper_ids import PaperIds
from pipeline.core.scope import load_scope
from pipeline.db.connection import SQLITE_BUSY_TIMEOUT_MS, SQLITE_TIMEOUT_SECONDS, STAGING_DB_PATH, open_readonly
from pipeline.topics.classifier import (
    CSLS_K,
    DEFAULT_MIN_SCOPE_RECALL,
    FEATURES,
    K_NN,
    L2,
    L2_ALPHA,
    L2_OOD,
    OOD_FEATURES,
    SCOPE_FEATURES,
    SEED_TRIM,
    TAU_MIN_FLOOR,
    answer_key_in_scope,
    assign,
    build_features,
    build_scope_base_features,
    calibration_metrics,
    detect_platforms,
    evaluate,
    evaluate_scope,
    fit_scope_model,
    fit_two_stage_model,
    label_matrix,
    ood_stack,
    oof_scope_predictions,
    oof_two_stage_predictions,
    predict_scope_model,
    predict_two_stage,
    prf,
    stack,
    stratified_multilabel_folds,
    subtopic_table,
    tune_scope_threshold,
    tune_two_stage_thresholds,
)
from pipeline.topics.data import EMBED_CONFIG_PATH, ROOT, load_papers
from pipeline.topics.reporting import write_assignment_report, write_scope_report

DEFAULT_SCOPE_OVERRIDES = ROOT / "data" / "scope_overrides.json"


def log(msg):
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def validate_answer_key_overlap(key: list[dict], train: list[dict], key_path: str = 'data/topics/answer_key.json') -> None:
    """Fail with an actionable error when a custom scope has too little overlap with the labelled answer key."""
    has_positive = any('/' in label for p in train for label in p.get('labels', ()))
    if len(key) < 5 or not train or not has_positive:
        raise ValueError(
            f"Not enough papers from {key_path} match this staging database "
            f"({len(key)} matched, {len(train)} training; need at least 5 matched and 1 labelled training paper). "
            "The default answer key covers the default venues for 2021–2026; widen the scope or pass --key with "
            "labelled papers from this scope."
        )


def load_scope_overrides(conn, path: Path = DEFAULT_SCOPE_OVERRIDES) -> tuple[dict[str, dict], list[str]]:
    """Load optional manual scope overrides keyed by current staging paper_id (resolved by DOI if moved)."""
    if not path.exists():
        return {}, []
    raw = json.loads(path.read_text(encoding='utf-8'))
    papers_map = raw.get('papers') or {}
    if not isinstance(papers_map, dict):
        raise ValueError(f"{path.name}: needs a \"papers\" mapping of paper_id -> entry")
    ids = PaperIds(conn)
    out: dict[str, dict] = {}
    unmatched: list[str] = []
    for pid, entry in papers_map.items():
        if not isinstance(entry, dict) or not isinstance(entry.get('in_scope'), bool):
            raise ValueError(f"{path.name}: {pid} must map to an object with boolean \"in_scope\", got {entry!r}")
        current = ids.resolve(pid, entry.get('doi'))
        if current:
            out[current] = entry
        else:
            unmatched.append(pid)
    return out, unmatched


def resolve_paper_scope(
    papers: list[dict],
    p_serve_scope: np.ndarray,
    tau_serve_scope: float,
    dedicated_venue_ids: frozenset[str] | set[str],
    scope_overrides: dict[str, dict],
) -> tuple[list[tuple[str, int, float, str]], np.ndarray]:
    """Combine manual overrides, dedicated-venue exemption, and calibrated general-venue scope gate."""
    n = len(papers)
    rows: list[tuple[str, int, float, str]] = []
    in_scope_mask = np.zeros(n, dtype=bool)
    for i, p in enumerate(papers):
        pid = p['id']
        p_val = round(float(p_serve_scope[i]), 4)
        if pid in scope_overrides:
            ov = scope_overrides[pid]
            keep = bool(ov['in_scope'])
            note = (ov.get('reason') or ('include' if keep else 'exclude')).strip()
            reason = f"override: {note}"
            score_out = p_val
        elif p.get('venue_id') in dedicated_venue_ids:
            keep = True
            reason = 'dedicated_venue'
            score_out = 1.0
        else:
            keep = bool(float(p_serve_scope[i]) >= float(tau_serve_scope))
            reason = 'model' if keep else 'model:out_of_scope'
            score_out = p_val
        in_scope_mask[i] = keep
        rows.append((pid, 1 if keep else 0, score_out, reason))
    return rows, in_scope_mask


def main(argv: list[str] | None = None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--db', default=STAGING_DB_PATH)
    ap.add_argument('--taxonomy', default=str(ROOT / 'data/taxonomy.json'))
    ap.add_argument('--key', default=str(ROOT / 'data/topics/answer_key.json'))
    ap.add_argument('--scope-overrides', default=str(DEFAULT_SCOPE_OVERRIDES))
    ap.add_argument('--out', default=str(ROOT / 'data/topics'))
    ap.add_argument('--no-write', action='store_true', help='evaluate only; do not write tables')
    ap.add_argument('--tau-min-floor', type=float, default=TAU_MIN_FLOOR,
                    help='never let the "no topic" cut-off fall below this calibrated confidence')
    ap.add_argument('--min-scope-recall', type=float, default=DEFAULT_MIN_SCOPE_RECALL,
                    help='minimum true-QIST recall on general-venue OOF papers when tuning tau_serve_scope')
    ap.add_argument('--d0', type=int, default=embedding.DEFAULT_D0,
                    help='number of top corpus PCs removed after centering (All-but-the-Top)')
    args = ap.parse_args(argv)
    t0 = time.time()

    scope = load_scope()
    dedicated_ids = scope.dedicated_venue_ids
    tax = json.loads(Path(args.taxonomy).read_text(encoding="utf-8"))
    plat_rules = {P['id']: P['rules'] for P in tax['platforms']}
    key = json.loads(Path(args.key).read_text(encoding="utf-8"))['papers']
    subs = subtopic_table(tax)
    m = len(subs)

    log('Loading papers…')
    model = embedding.model_id(embedding.load_config(EMBED_CONFIG_PATH))
    papers, E = load_papers(Path(args.db), None, model)
    n = len(papers)
    idx = {p['id']: i for i, p in enumerate(papers)}
    log(f'  {n:,} papers, {m} subtopics')

    iso_before = embedding.isotropy_stats(E)
    geom = embedding.fit_geometry(E, d0=args.d0, model=model)
    Ec_preview = embedding.transform_embeddings(E, geom, normalize=True)
    iso_after = embedding.isotropy_stats(Ec_preview)
    log(f'  All-but-the-Top geometry (d0={geom["d0"]}): mean pairwise cos '
        f'{iso_before["mean_cos"]:.3f} -> {iso_after["mean_cos"]:.3f}')

    F, seed_counts, main_texts = build_features(papers, E, subs, log_fn=log, geometry=geom)
    plats = detect_platforms(papers, plat_rules, main_texts)
    scope_base = build_scope_base_features(F['ood'], papers, plats, core_topic_ids=scope.core_topic_ids)
    Ec = F['Ec']

    # Entries are found by OpenAlex id, or by DOI when OpenAlex has changed the id (pipeline/core/paper_ids.py).
    with open_readonly(Path(args.db)) as con:
        paper_ids = PaperIds(con)
        scope_overrides, unmatched_ov = load_scope_overrides(con, Path(args.scope_overrides))
    if unmatched_ov:
        log(f'  {len(unmatched_ov)} scope-override paper(s) match no paper in staging')

    found = []
    for p in key:
        current = paper_ids.resolve(p['paper_id'], p.get('doi'))
        if current in idx:
            found.append(dict(p, paper_id=current))
    if len(found) < len(key):
        log(f'  {len(key) - len(found)} answer-key paper(s) match no paper in staging')
    key = found
    train = [p for p in key if p['why_sampled'] != 'random']
    test = [p for p in key if p['why_sampled'] == 'random']
    log(f'Answer key: {len(train)} training papers, {len(test)} held-out random papers')
    try:
        validate_answer_key_overlap(key, train, args.key)
    except ValueError as err:
        raise SystemExit(f'Error: {err}') from err

    def xy(ps):
        rows = np.array([idx[p['paper_id']] for p in ps], dtype=np.int64)
        X = stack(F, rows)
        OOD = ood_stack(F, rows)
        Y, M = label_matrix(ps, subs)
        return rows, X, OOD, Y, M

    tr_rows, Xtr, OODtr, Ytr, Mtr = xy(train)

    # Decoupled paper-level QIST serving scope gate (applied to broad-scope venues; dedicated QIST venues are exempt).
    y_scope_tr = np.array([1.0 if answer_key_in_scope(p) else 0.0 for p in train], dtype=np.float64)
    tr_general = np.array([papers[r].get('venue_id') not in dedicated_ids for r in tr_rows], dtype=bool)
    scope_model = fit_scope_model(scope_base[tr_rows], Ec[tr_rows], y_scope_tr, l2=L2_OOD, monotone=True)
    P_serve_tr_oof = oof_scope_predictions(
        scope_base[tr_rows], Ec[tr_rows], y_scope_tr, n_folds=min(5, len(train)), seed=7, l2=L2_OOD, monotone=True,
    )
    tau_serve_scope, ev_scope_oof = tune_scope_threshold(
        P_serve_tr_oof, y_scope_tr, eval_mask=tr_general, min_qist_recall=args.min_scope_recall,
    )
    if ev_scope_oof.get('fallback_reason'):
        log(f'Scope gate fallback ({ev_scope_oof["fallback_reason"]}): tau_serve_scope=0.0 (all general-venue papers kept)')
    else:
        log(
            f'Scope gate (OOF general): tau_serve_scope={tau_serve_scope:.4f}; '
            f'QIST recall {ev_scope_oof["qist_prf"][1]:.1%}, '
            f'OOD P/R/F1 {ev_scope_oof["ood_prf"][0]:.1%}/{ev_scope_oof["ood_prf"][1]:.1%}/{ev_scope_oof["ood_prf"][2]:.3f}'
        )

    # Stage-1 monotone OOD gate + Stage-2 unweighted Empirical-Bayes conditional model for subtopics.
    model_2s = fit_two_stage_model(Xtr, OODtr, Ytr, Mtr, train, l2=L2, l2_ood=L2_OOD, l2_alpha=L2_ALPHA)
    P_tr_oof, P_scope_tr_oof = oof_two_stage_predictions(
        Xtr, OODtr, Ytr, Mtr, train, n_folds=min(5, len(train)), seed=7, l2=L2, l2_ood=L2_OOD, l2_alpha=L2_ALPHA,
    )
    _, tau, tau_min, tau_scope, ev_tr_oof = tune_two_stage_thresholds(
        P_tr_oof, P_scope_tr_oof, Ytr, Mtr, subs, train, tau_min_floor=args.tau_min_floor,
    )
    log(
        f'Trained (OOF): tau={tau:.3f} tau_min={tau_min:.3f} tau_scope={tau_scope:.3f}; '
        f'OOF subtopic F1 {ev_tr_oof["subtopic_prf"][2]:.3f}, '
        f'Brier {ev_tr_oof["brier"]:.4f}, ECE {ev_tr_oof["ece"]:.4f}'
    )

    # Held-out evaluation on random papers.
    if test:
        te_rows, Xte, OODte, Yte, Mte = xy(test)
        Pte, P_scope_te, _ = predict_two_stage(model_2s, Xte, OODte)
        Ate = assign(Pte, tau, tau_min, P_scope=P_scope_te, tau_scope=tau_scope)
        ev_te = evaluate(Ate, Pte, Yte, Mte, subs, test)
        y_scope_te = np.array([1.0 if answer_key_in_scope(p) else 0.0 for p in test], dtype=np.float64)
        te_general = np.array([papers[r].get('venue_id') not in dedicated_ids for r in te_rows], dtype=bool)
        P_serve_te = predict_scope_model(scope_model, scope_base[te_rows], Ec[te_rows])
        ev_scope_te_gen = evaluate_scope(P_serve_te, y_scope_te, tau_serve_scope, eval_mask=te_general)
        ev_scope_te_all = evaluate_scope(P_serve_te, y_scope_te, tau_serve_scope, eval_mask=None)
    else:
        log('  No held-out random papers in this scope; skipping held-out random evaluation.')
        ev_te = evaluate(
            np.zeros((0, m), bool),
            np.zeros((0, m), dtype=np.float64),
            np.zeros((0, m), np.float32),
            np.zeros((0, m), np.float32),
            subs,
            [],
        )
        ev_scope_te_gen = evaluate_scope(np.zeros(0), np.zeros(0), tau_serve_scope)
        ev_scope_te_all = evaluate_scope(np.zeros(0), np.zeros(0), tau_serve_scope)

    # True nested stratified 5-fold CV over the whole key for per-subtopic F1 and calibration.
    log('Nested stratified 5-fold CV per-subtopic accuracy…')
    _, Xall, OODall, Yall, Mall = xy(key)
    in_scope_all = np.array([bool(p.get('labels')) for p in key], dtype=bool)
    k_outer = min(5, len(key))
    folds = stratified_multilabel_folds(Yall, n_folds=k_outer, seed=7, in_scope=in_scope_all)
    Acv = np.zeros_like(Yall, bool)
    Pcv = np.zeros_like(Yall, dtype=np.float64)
    for f in range(k_outer):
        tr, te = folds != f, folds == f
        if not tr.any() or not te.any():
            continue
        tr_papers = [key[i] for i in np.where(tr)[0]]
        mod_f = fit_two_stage_model(Xall[tr], OODall[tr], Yall[tr], Mall[tr], tr_papers,
                                    l2=L2, l2_ood=L2_OOD, l2_alpha=L2_ALPHA)
        P_in_oof, Ps_in_oof = oof_two_stage_predictions(
            Xall[tr], OODall[tr], Yall[tr], Mall[tr], tr_papers,
            n_folds=min(3, len(tr_papers)), seed=17 + f, l2=L2, l2_ood=L2_OOD, l2_alpha=L2_ALPHA,
        )
        _, ta, tm, ts, _ = tune_two_stage_thresholds(
            P_in_oof, Ps_in_oof, Yall[tr], Mall[tr], subs, tr_papers, tau_min_floor=args.tau_min_floor,
        )
        P_te_f, Ps_te_f, _ = predict_two_stage(mod_f, Xall[te], OODall[te])
        Pcv[te] = P_te_f
        Acv[te] = assign(P_te_f, ta, tm, P_scope=Ps_te_f, tau_scope=ts)

    cv_cal = calibration_metrics(Pcv, Yall, Mall)
    per_sub = []
    for j, s in enumerate(subs):
        tp = int((Acv[:, j] & (Yall[:, j] == 1) & (Mall[:, j] == 1)).sum())
        fp = int((Acv[:, j] & (Yall[:, j] == 0) & (Mall[:, j] == 1)).sum())
        fn = int((~Acv[:, j] & (Yall[:, j] == 1) & (Mall[:, j] == 1)).sum())
        p_, r_, f_ = prf(tp, fp, fn)
        per_sub.append({'id': s['id'], 'name': s['name'], 'support': tp + fn, 'precision': p_, 'recall': r_, 'f1': f_,
                        'seeds': int(seed_counts[j])})

    # Score all papers for both serving scope and subtopics.
    log('Scoring all papers…')
    P_all = np.zeros((n, m), np.float32)
    P_scope_all = np.zeros(n, np.float32)
    P_serve_all = np.zeros(n, np.float32)
    for s0 in range(0, n, 4096):
        rows = np.arange(s0, min(n, s0 + 4096))
        Pj, Ps, _ = predict_two_stage(model_2s, stack(F, rows), ood_stack(F, rows))
        P_all[rows] = Pj.astype(np.float32)
        P_scope_all[rows] = Ps.astype(np.float32)
        P_serve_all[rows] = predict_scope_model(scope_model, scope_base[rows], Ec[rows]).astype(np.float32)

    scope_rows, in_scope_mask = resolve_paper_scope(
        papers, P_serve_all, tau_serve_scope, dedicated_ids, scope_overrides,
    )
    A_all = assign(P_all, tau, tau_min, P_scope=P_scope_all, tau_scope=tau_scope)
    A_all[~in_scope_mask] = False

    # Platform accuracy on the held-out random papers.
    ptp = pfp = pfn = 0
    for p in test:
        pred = set(plats.get(idx[p['paper_id']], {}))
        true = set(p['platforms'])
        ptp += len(pred & true)
        pfp += len(pred - true)
        pfn += len(true - pred)
    plat_prf = prf(ptp, pfp, pfn)

    # Summarize scope gate counts by reason and by venue, plus borderline broad-scope papers for audit.
    dedicated_kept = sum(1 for _, kept, _, r in scope_rows if kept and r == 'dedicated_venue')
    general_kept = sum(1 for _, kept, _, r in scope_rows if kept and r == 'model')
    override_inc = sum(1 for _, kept, _, r in scope_rows if kept and r.startswith('override:'))
    general_exc = sum(1 for _, kept, _, r in scope_rows if not kept and r == 'model:out_of_scope')
    override_exc = sum(1 for _, kept, _, r in scope_rows if not kept and r.startswith('override:'))
    scope_stats = {
        'total_papers': n,
        'in_scope': int(in_scope_mask.sum()),
        'out_of_scope': int((~in_scope_mask).sum()),
        'dedicated_kept': dedicated_kept,
        'general_kept': general_kept,
        'override_included': override_inc,
        'general_excluded': general_exc,
        'override_excluded': override_exc,
    }
    by_venue: dict[tuple[str, str], list[int]] = defaultdict(lambda: [0, 0])
    borderline: list[dict] = []
    for i, (pid, kept, p_sc, reason) in enumerate(scope_rows):
        vname = papers[i].get('venue') or '(unknown)'
        vid = papers[i].get('venue_id') or ''
        policy = 'dedicated' if vid in dedicated_ids else 'broad-scope'
        by_venue[(vname, policy)][0] += 1
        by_venue[(vname, policy)][1] += kept
        if policy == 'broad-scope' and reason in ('model', 'model:out_of_scope') and abs(p_sc - tau_serve_scope) <= 0.10:
            borderline.append({
                'paper_id': pid,
                'venue': vname,
                'title': papers[i].get('title') or '',
                'p_scope': p_sc,
                'in_scope': bool(kept),
                'dist': abs(p_sc - tau_serve_scope),
            })
    borderline.sort(key=lambda b: (b['dist'], b['paper_id']))
    per_venue_rows = [
        {'venue': vname, 'policy': policy, 'total': tot, 'kept': kept, 'excluded': tot - kept}
        for (vname, policy), (tot, kept) in sorted(
            by_venue.items(), key=lambda kv: (kv[0][1] == 'dedicated', -(kv[1][0] - kv[1][1]), kv[0][0])
        )
    ]

    counts_sub = A_all.sum(0)
    stats = {
        'papers': n,
        'in_scope_papers': scope_stats['in_scope'],
        'out_of_scope_papers': scope_stats['out_of_scope'],
        'assigned': int(A_all.any(1).sum()),
        'no_topic': int((~A_all.any(1)).sum()),
        'labels_per_paper': float(A_all.sum(1).mean()) if n else 0.0,
        'platform_papers': {k: sum(k in v for v in plats.values()) for k in plat_rules},
    }

    def _ser(d: dict) -> dict:
        return {k: (list(v) if isinstance(v, tuple) else v) for k, v in d.items()}

    generated_at = datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')
    cond = model_2s['conditional']
    ood = model_2s['ood']
    scope_report_data = {
        'generated_at': generated_at,
        'tau_serve_scope': tau_serve_scope,
        'min_qist_recall': float(args.min_scope_recall),
        'scope_features': SCOPE_FEATURES,
        'scope_weights': dict(zip(['bias'] + SCOPE_FEATURES, map(float, scope_model['w']))),
        'scope_scaler': {'mu': scope_model['mu'].tolist(), 'sd': scope_model['sd'].tolist()},
        'stats': scope_stats,
        'eval_train_oof': _ser(ev_scope_oof),
        'eval_random_general': _ser(ev_scope_te_gen),
        'eval_random_all': _ser(ev_scope_te_all),
        'per_venue': per_venue_rows,
        'borderline': [{k: v for k, v in b.items() if k != 'dist'} for b in borderline[:100]],
    }
    model_out = {
        'model_version': 3,
        'generated_at': generated_at,
        'embedding_model': model,
        'geometry': {'d0': geom['d0'], 'isotropy_before': iso_before, 'isotropy_after': iso_after},
        'features': FEATURES,
        'ood_features': OOD_FEATURES,
        'weights': {'bias': float(cond['bias']), **dict(zip(FEATURES, map(float, cond['w'])))},
        'subtopic_biases': {subs[j]['id']: float(cond['alpha'][j]) for j in range(m)},
        'ood_weights': dict(zip(['bias'] + OOD_FEATURES, map(float, ood['w']))),
        'scaler': {'mu': cond['mu'].tolist(), 'sd': cond['sd'].tolist()},
        'ood_scaler': {'mu': ood['mu'].tolist(), 'sd': ood['sd'].tolist()},
        'tau': tau,
        'tau_min': tau_min,
        'tau_scope': tau_scope,
        'scope_gate': {
            'features': SCOPE_FEATURES,
            'weights': scope_report_data['scope_weights'],
            'scaler': scope_report_data['scope_scaler'],
            'tau_serve_scope': tau_serve_scope,
            'min_qist_recall': float(args.min_scope_recall),
            'stats': scope_stats,
            'eval_train_oof': scope_report_data['eval_train_oof'],
            'eval_random_general': scope_report_data['eval_random_general'],
            'eval_random_all': scope_report_data['eval_random_all'],
        },
        'l2': L2,
        'l2_ood': L2_OOD,
        'l2_alpha': L2_ALPHA,
        'k_nn': K_NN,
        'csls_k': CSLS_K,
        'seed_trim': SEED_TRIM,
        'stats': stats,
        'eval_train_oof': _ser(ev_tr_oof),
        'eval_random': _ser(ev_te),
        'eval_cv_calibration': cv_cal,
        'platform_prf': list(plat_prf),
        'per_subtopic_cv': per_sub,
    }
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    embedding.save_geometry(out / 'embedding_geometry.json', geom)
    (out / 'assignment_model.json').write_text(json.dumps(model_out, indent=1, default=float) + '\n', encoding='utf-8')
    write_assignment_report(out / 'assignment_report.md', model_out, subs, counts_sub, len(test))
    write_scope_report(out / 'scope_report.md', scope_report_data)

    if not args.no_write:
        log('Writing paper_scope, paper_subtopics and paper_platforms…')
        rows = []
        for i, p in enumerate(papers):
            js = np.where(A_all[i])[0]
            js = js[np.argsort(-P_all[i, js])]
            for r, j in enumerate(js):
                t, s_ = subs[j]['id'].split('/')
                rows.append((p['id'], t, s_, round(float(P_all[i, j]), 4), r))
        con = sqlite3.connect(args.db, timeout=SQLITE_TIMEOUT_SECONDS)
        con.execute(f"PRAGMA busy_timeout={SQLITE_BUSY_TIMEOUT_MS}")
        try:
            with con:
                con.execute('DROP TABLE IF EXISTS paper_scope')
                con.execute("""
                    CREATE TABLE paper_scope (
                        paper_id TEXT PRIMARY KEY,
                        in_scope INTEGER NOT NULL,
                        p_scope REAL,
                        reason TEXT NOT NULL
                    )
                """)
                con.execute('DROP TABLE IF EXISTS paper_subtopics')
                con.execute("""
                    CREATE TABLE paper_subtopics (
                        paper_id TEXT NOT NULL, topic_id TEXT NOT NULL, subtopic_id TEXT NOT NULL,
                        confidence REAL NOT NULL, rank INTEGER NOT NULL,
                        PRIMARY KEY (paper_id, subtopic_id)
                    )
                """)
                con.execute('DROP TABLE IF EXISTS paper_platforms')
                con.execute("""
                    CREATE TABLE paper_platforms (
                        paper_id TEXT NOT NULL, platform_id TEXT NOT NULL, evidence TEXT,
                        PRIMARY KEY (paper_id, platform_id)
                    )
                """)
                con.executemany('INSERT INTO paper_scope VALUES (?,?,?,?)', scope_rows)
                con.executemany('INSERT INTO paper_subtopics VALUES (?,?,?,?,?)', rows)
                con.executemany('INSERT INTO paper_platforms VALUES (?,?,?)',
                                [(papers[i]['id'], k, ev) for i, d_ in plats.items() for k, ev in d_.items()])
                con.execute('CREATE INDEX IF NOT EXISTS idx_paper_scope_in ON paper_scope(in_scope)')
                con.execute('CREATE INDEX IF NOT EXISTS idx_paper_subtopics_sub ON paper_subtopics(subtopic_id)')
                con.execute('CREATE INDEX IF NOT EXISTS idx_paper_subtopics_topic ON paper_subtopics(topic_id)')
        finally:
            con.close()
        log(f'  {len(scope_rows):,} paper_scope rows ({scope_stats["in_scope"]:,} in-scope, '
            f'{scope_stats["out_of_scope"]:,} excluded); {len(rows):,} paper-subtopic rows')
    log(f'Done in {time.time() - t0:.0f} s. Reports: {out / "assignment_report.md"}, {out / "scope_report.md"}')


if __name__ == '__main__':
    main()
