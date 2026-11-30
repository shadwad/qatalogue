"""Reporting for topic discovery and assignment."""
from __future__ import annotations

from collections import Counter
from pathlib import Path

import numpy as np

from pipeline.topics.clustering import dirichlet_log_odds_z


def profile(ids_local, papers, E, toks, df, n_all, display, probes_by_paper, probe_labels, years_recent,
            *, parent_members=None):
    """Profile one cluster. ids_local: indexes into the global paper list.

    When ``parent_members`` is supplied (for subtopics), term scores compare the subtopic against its
    parent topic using Monroe et al. (2008) Dirichlet-smoothed log-odds z-scores.
    """
    idx = np.array(ids_local)
    c = E[idx].mean(0)
    c /= np.linalg.norm(c) + 1e-12
    sims = E[idx] @ c
    reps = idx[np.argsort(-sims)[:6]]
    tcount = Counter(t for i in idx for t in toks[i])
    size = len(idx)
    use_parent = parent_members is not None and len(parent_members) > size and len(parent_members) < n_all
    bg_df = Counter(t for i in parent_members for t in toks[i]) if use_parent else df
    bg_n = len(parent_members) if use_parent else n_all
    alpha0 = min(50.0, max(5.0, 0.2 * bg_n))

    def top(prefix, k):
        out = []
        for t, m in tcount.items():
            if not t.startswith(prefix) or m < 3:
                continue
            share = m / size
            bg_rate = bg_df[t] / max(bg_n, 1)
            if bg_rate <= 0:
                continue
            lift = share / bg_rate
            if lift <= 1.0:
                continue
            z = dirichlet_log_odds_z(m, size, int(bg_df[t]), bg_n, df[t] / max(n_all, 1), alpha0)
            if z > 0.0:
                out.append((z, t, share, lift))
        out.sort(reverse=True)
        return [{"term": display.get(t, t.split(":", 1)[1]), "token": t, "share": round(s, 3), "lift": round(l, 1)}
                for _, t, s, l in out[:k]]

    years = [papers[i]["year"] for i in idx if papers[i]["year"]]
    recent = sum(y >= years_recent for y in years) / max(len(years), 1)
    venues = Counter(papers[i]["venue"] for i in idx if papers[i]["venue"]).most_common(4)
    quant_ph = tcount.get("ax:quant-ph", 0) / size
    pr = Counter(p for i in idx for p in probes_by_paper.get(i, ()))
    return {
        "size": size,
        "share": round(size / n_all, 4),
        "cohesion": round(float(sims.mean()), 3),
        "median_year": int(np.median(years)) if years else None,
        "recent_share": round(recent, 3),
        "keywords": top("kw:", 12),
        "concepts": top("c:", 6),
        "openalex_topics": top("t:", 4),
        "arxiv": top("ax:", 4),
        "quant_ph_share": round(quant_ph, 3),
        "venues": [{"venue": v, "share": round(m / size, 3)} for v, m in venues],
        "probes": {probe_labels[p]: round(m / size, 3) for p, m in pr.most_common() if m / size >= 0.05},
        "examples": [{"id": papers[i]["id"], "title": papers[i]["title"], "year": papers[i]["year"]} for i in reps],
        "_centroid": c,
    }


def draft_name(prof) -> str:
    kws = [k["term"] for k in prof["keywords"][:3]]
    return " · ".join(kws) if kws else (prof["concepts"][0]["term"] if prof["concepts"] else "Unnamed")


def no_nan(x):
    """JSON has no NaN: write missing measurements as null."""
    if isinstance(x, float) and x != x:
        return None
    if isinstance(x, dict):
        return {k: no_nan(v) for k, v in x.items()}
    if isinstance(x, (list, tuple)):
        return [no_nan(v) for v in x]
    return x


def fmt_terms(lst, k=8):
    return ", ".join(f"{x['term']} ({x['share']:.0%}, ×{x['lift']:g})" for x in lst[:k]) or "—"


def scan_table(rows):
    has_mi = any("stability_ami" in r for r in rows)
    if has_mi:
        out = ["| resolution | clusters | largest | ARI | AMI | VI (bits) | distinctness | silhouette | core agreement | score |",
               "|---|---|---|---|---|---|---|---|---|---|"]
    else:
        out = ["| resolution | clusters | largest | stability (ARI) | distinctness | silhouette | core agreement | score |",
               "|---|---|---|---|---|---|---|---|"]
    for r in rows:
        f = lambda v: "—" if v is None or v != v else f"{v:.3f}"
        mark = " **← chosen**" if r.get("chosen") else (" (Pareto)" if r.get("pareto") else ("" if r["eligible"] else " (out of range)"))
        if has_mi:
            out.append(
                f"| {r['resolution']} | {r['clusters']} | {r['largest_share']:.0%} | {f(r['stability'])} | "
                f"{f(r.get('stability_ami'))} | {f(r.get('stability_vi'))} | {f(r['distinctness'])} | "
                f"{f(r['coherence'])} | {f(r['core_agreement'])} | {f(r.get('score'))}{mark} |"
            )
        else:
            out.append(f"| {r['resolution']} | {r['clusters']} | {r['largest_share']:.0%} | {f(r['stability'])} | "
                       f"{f(r['distinctness'])} | {f(r['coherence'])} | {f(r['core_agreement'])} | "
                       f"{f(r.get('score'))}{mark} |")
    return "\n".join(out)


def write_discovery_report(path: Path, result: dict):
    L = []
    m = result["meta"]
    L += ["# Topic discovery report",
          "",
          f"Generated {m['generated_at']} from {m['papers']:,} papers ({m['model']}). Took {m['seconds']:.0f} s.",
          "",
          "This is a proposal. Names are drafted from each group's most distinctive keywords; nothing here is shown in",
          "the app until it is curated into `data/taxonomy.json`.",
          "",
          "## How the number of topics was chosen",
          "",
          f"Similarity graph: {m['edges']:,} links; {m['metadata_reordered']:.0%} of neighbour slots were changed by the",
          "shared-metadata bonus. Each resolution below was clustered, small clusters merged, and scored. Only rows inside",
          f"the sidebar range ({result['params']['topics']['count_range'][0]}–{result['params']['topics']['count_range'][1]} topics,"
          f" none over {result['params']['topics']['max_share']:.0%} of papers) are eligible; the score is the weighted"
          " mean rank of the four measures.",
          "",
          scan_table(result["scan"]["topics"]),
          "",
          "- **Stability:** adjusted Rand index between the full clustering and re-clusterings of random 80% samples (1 = identical).",
          "- **Distinctness:** 1 − the largest overlap between a cluster's top-15 metadata terms and any other cluster's, averaged.",
          "- **Silhouette:** how much closer papers are to their own cluster than to the next one (cosine, 3,000-paper sample).",
          "- **Core agreement:** for papers that ≥2 sources place in one reference field (QEC, QML, variational, sensing, QKD),",
          "  the share that land in that field's main cluster, averaged over fields.",
          "",
          "## Proposed topics",
          "",
          "⚠ marks clusters that keep less than half their papers together when re-clustered (best-match Jaccard < 0.5):",
          "candidates to merge into a neighbour.",
          ""]
    for t in result["topics"]:
        L += [f"### {t['id']}. {t['draft_name']}" + (" ⚠ unstable" if t["stability"] < 0.5 else ""),
              "",
              f"**{t['size']:,} papers** ({t['share']:.1%}) · median year {t['median_year']} · "
              f"{t['recent_share']:.0%} since {m['recent_year']} · survives re-clustering {t['stability']:.0%} · "
              f"closest topic: {t['nearest']['id']} ({t['nearest']['similarity']:.2f})",
              "",
              f"- **Keywords:** {fmt_terms(t['keywords'], 10)}",
              f"- **Concepts:** {fmt_terms(t['concepts'], 5)}",
              f"- **OpenAlex topics:** {fmt_terms(t['openalex_topics'], 3)}",
              f"- **arXiv:** {fmt_terms(t['arxiv'], 4)} · quant-ph {t['quant_ph_share']:.0%}",
              "- **Venues:** " + ", ".join(f"{v['venue']} {v['share']:.0%}" for v in t["venues"]),
              "- **Reference fields & platforms (≥5%):** " + (", ".join(f"{k} {v:.0%}" for k, v in t["probes"].items()) or "—"),
              "- **Representative papers:**"]
        L += [f"  - {e['title']} ({e['year']})" for e in t["examples"][:4]]
        L += ["", f"**Subtopics** — {len(t['subtopics'])} chosen at resolution {t['subtopic_resolution']}"
              + (" (scan in discovery.json)" if t["subtopic_scan"] else " (topic too small to split)"), ""]
        if t["subtopics"]:
            L += ["| | subtopic (draft) | papers | stable | top keywords | example |", "|---|---|---|---|---|---|"]
            for s in t["subtopics"]:
                flag = " ⚠" if s["stability"] < 0.5 else ""
                L.append(f"| {s['id']} | {s['draft_name']} | {s['size']:,} | {s['stability']:.0%}{flag} | "
                         f"{', '.join(k['term'] for k in s['keywords'][:6])} | {s['examples'][0]['title'][:90]} |")
        L.append("")
    L += ["## Hardware platforms (a separate facet)", "",
          "Platforms cut across topics (a QEC paper can be about superconducting qubits), so they are detected by rules,",
          "not clustering. Counts are papers where ≥2 sources agree.", "",
          "| platform | papers | main topics |", "|---|---|---|"]
    for p in result["platforms"]:
        L.append(f"| {p['label']} | {p['papers']:,} | " + ", ".join(f"{x['topic']} {x['share']:.0%}" for x in p["topics"][:3]) + " |")
    L += ["", "## Reference fields", "", "| field | core papers | main topic | share in it |", "|---|---|---|---|"]
    for f in result["reference_fields"]:
        L.append(f"| {f['label']} | {f['papers']:,} | {f['main_topic']} | {f['main_share']:.0%} |")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(L) + "\n", encoding="utf-8")


def write_assignment_report(path: Path, mo, subs, counts_sub, n_test):
    te = mo['eval_random']
    pct = lambda x: f'{x:.1%}'
    scope_clause = (
        f"Papers must clear the Stage-1 in-scope gate (P_scope ≥ {mo['tau_scope']:.3f}); in-scope papers get "
        if 'tau_scope' in mo else "Every paper gets "
    )
    L = ['# Topic assignment report', '',
         f"Generated {mo['generated_at']}. {mo['stats']['papers']:,} papers.", '',
         f"{scope_clause}each subtopic with calibrated confidence ≥ {mo['tau']:.3f}, and at least their best one if "
         f"that is ≥ {mo['tau_min']:.3f}; below that a paper gets no topic. Weights were trained on the non-random "
         f"answer-key papers with out-of-fold threshold selection; the numbers below are on the {n_test} held-out "
         "random papers.", '',
         '| | Assignment |', '|---|---|',
         f"| Top subtopic among the paper's labels | {pct(te['top1_subtopic'])} |",
         f"| Top topic among the paper's labels | {pct(te['top1_topic'])} |",
         f"| Subtopic precision / recall / F1 | {pct(te['subtopic_prf'][0])} / {pct(te['subtopic_prf'][1])} / {te['subtopic_prf'][2]:.3f} |",
         f"| Topic precision / recall / F1 | {pct(te['topic_prf'][0])} / {pct(te['topic_prf'][1])} / {te['topic_prf'][2]:.3f} |",
         f"| \"No topic\" precision / recall | {pct(te['no_topic_prf'][0])} / {pct(te['no_topic_prf'][1])} |",
         f"| Subtopics per paper | {te['labels_per_paper']:.2f} |"]
    if 'brier' in te and 'ece' in te:
        L.append(f"| Calibration: Brier / ECE (10-bin) | {te['brier']:.4f} / {te['ece']:.4f} |")
    L += ['',
          f"Platforms (rules) on the random papers: precision {pct(mo['platform_prf'][0])}, recall {pct(mo['platform_prf'][1])}.", '',
          f"Whole collection: {mo['stats']['assigned']:,} papers assigned, {mo['stats']['no_topic']:,} with no topic, "
          f"{mo['stats']['labels_per_paper']:.2f} subtopics per paper."]

    if mo.get('ood_weights'):
        L += ['', '## Stage-1 OOD gate weights (monotone, standardised features)', '',
              '| feature | weight |', '|---|---|'] + [f'| {k} | {v:+.2f} |' for k, v in mo['ood_weights'].items()]

    L += ['', '## Stage-2 conditional weights (standardised features)', '',
          '| feature | weight |', '|---|---|'] + [f'| {k} | {v:+.2f} |' for k, v in mo['weights'].items()]

    if mo.get('subtopic_biases'):
        ranked_alpha = sorted(mo['subtopic_biases'].items(), key=lambda kv: kv[1], reverse=True)
        extreme = ranked_alpha[:5] + (ranked_alpha[-5:] if len(ranked_alpha) > 5 else [])
        seen = set()
        dedup_extreme = [kv for kv in extreme if not (kv[0] in seen or seen.add(kv[0]))]
        L += ['', '## Empirical-Bayes per-subtopic intercept shifts (largest ±)', '',
              '| subtopic | α_j (logit) |', '|---|---|'] + [f'| {k} | {v:+.2f} |' for k, v in dedup_extreme]

    L += ['', '## Per-subtopic accuracy (nested stratified 5-fold CV over the whole key)', '',
          'A subtopic with F1 below 0.6 is flagged: it may be too hard to separate from its neighbours.', '',
          '| subtopic | key examples | precision | recall | F1 | papers assigned | seeds |', '|---|---|---|---|---|---|---|']
    for j, ps in sorted(enumerate(mo['per_subtopic_cv']), key=lambda x: x[1]['f1']):
        flag = ' ⚠' if ps['f1'] < 0.6 else ''
        L.append(f"| {ps['name']}{flag} | {ps['support']} | {ps['precision']:.2f} | {ps['recall']:.2f} | {ps['f1']:.2f} | {int(counts_sub[j]):,} | {ps['seeds']:,} |")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('\n'.join(L) + '\n', encoding="utf-8")


def write_scope_report(path: Path, report_data: dict) -> None:
    """Write data/topics/scope_report.md auditing the paper-level QIST serving scope gate."""
    pct = lambda x: f'{x:.1%}'
    ev = report_data.get('eval_random_general') or {}
    ev_oof = report_data.get('eval_train_oof') or {}
    stats = report_data.get('stats') or {}
    L = [
        '# QIST scope gate report',
        '',
        f"Generated {report_data['generated_at']}. {stats.get('total_papers', 0):,} staged research papers: "
        f"**{stats.get('in_scope', 0):,} in scope** ({stats.get('dedicated_kept', 0):,} dedicated QIST venues, "
        f"{stats.get('general_kept', 0):,} broad-scope kept, {stats.get('override_included', 0):,} manual include), "
        f"**{stats.get('out_of_scope', 0):,} excluded** ({stats.get('general_excluded', 0):,} model, "
        f"{stats.get('override_excluded', 0):,} manual exclude).",
        '',
        f"Serving threshold: `tau_serve_scope = {report_data['tau_serve_scope']:.4f}` "
        f"(tuned on general-venue OOF predictions with true-QIST recall floor ≥ {pct(report_data['min_qist_recall'])}).",
        '',
    ]
    if ev.get('n_eval', 0) > 0:
        L += [
            f"## Held-out random broad-scope papers ({ev['n_eval']} papers: {ev['n_in_scope']} in-scope, {ev['n_out_of_scope']} out-of-scope)",
            '',
            '| Metric | Value |',
            '|---|---|',
            f"| True-QIST precision / recall / F1 | {pct(ev['qist_prf'][0])} / {pct(ev['qist_prf'][1])} / {ev['qist_prf'][2]:.3f} |",
            f"| Out-of-scope precision / recall / F1 | {pct(ev['ood_prf'][0])} / {pct(ev['ood_prf'][1])} / {ev['ood_prf'][2]:.3f} |",
            f"| Calibration: Brier / ECE (10-bin) | {ev['brier']:.4f} / {ev['ece']:.4f} |",
            '',
        ]
    if ev_oof.get('n_eval', 0) > 0:
        L += [
            f"## Training OOF evaluation ({ev_oof['n_eval']} papers: {ev_oof['n_in_scope']} in-scope, {ev_oof['n_out_of_scope']} out-of-scope)",
            '',
            f"- True-QIST precision / recall: {pct(ev_oof['qist_prf'][0])} / {pct(ev_oof['qist_prf'][1])}",
            f"- Out-of-scope precision / recall / F1: {pct(ev_oof['ood_prf'][0])} / {pct(ev_oof['ood_prf'][1])} / {ev_oof['ood_prf'][2]:.3f}",
            '',
        ]
    weights = report_data.get('scope_weights') or {}
    if weights:
        L += ['## Scope gate weights (monotone, standardised features)', '', '| feature | weight |', '|---|---|']
        for k, v in weights.items():
            L.append(f'| {k} | {v:+.2f} |')
        L.append('')

    venues = report_data.get('per_venue') or []
    if venues:
        L += [
            '## Per-venue scope summary',
            '',
            '| Venue | Policy | Staged | Kept | Excluded | Kept % |',
            '|---|---|---:|---:|---:|---:|',
        ]
        for row in venues:
            tot = max(row['total'], 1)
            L.append(
                f"| {row['venue']} | {row['policy']} | {row['total']:,} | {row['kept']:,} | "
                f"{row['excluded']:,} | {row['kept'] / tot:.1%} |"
            )
        L.append('')

    borderline = report_data.get('borderline') or []
    L += [
        f"## Borderline broad-scope papers near threshold ({len(borderline)} shown)",
        '',
        'Papers within ±0.10 of `tau_serve_scope`. Review and override in `data/scope_overrides.json` if needed.',
        '',
    ]
    if borderline:
        for b in borderline:
            status = 'kept' if b['in_scope'] else 'excluded'
            L.append(f"- `{b['paper_id']}` ({b['p_scope']:.3f}, {status}) {b['venue']}: {b['title'][:120]}")
    else:
        L.append('_None._')
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('\n'.join(L) + '\n', encoding='utf-8')
