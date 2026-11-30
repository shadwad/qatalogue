"""Similarity graph construction, Leiden clustering, and partition quality evaluation."""
from __future__ import annotations

import math
import re
import sys
import time
from collections import Counter, defaultdict

import numpy as np

from pipeline.core import embedding
from pipeline.topics.data import clean_title, knn

SOURCE_OF = {"kw": "keyword", "c": "concept", "t": "openalex_topic", "ax": "arxiv"}


def _import_graph_libs():
    try:
        import igraph as ig
        import leidenalg as la
        return ig, la
    except ImportError:  # pragma: no cover
        sys.exit("discover_topics.py needs igraph and leidenalg: ./.venv/bin/pip install -r pipeline/requirements.txt")


def norm_word(w: str) -> str:
    if len(w) > 4 and w.endswith("ies"):
        return w[:-3] + "y"
    if len(w) > 3 and w.endswith("s") and not w.endswith(("ss", "us", "is")):
        return w[:-1]
    return w


def norm_keyword(k: str) -> str:
    k = clean_title(k).lower().replace("–", "-").replace("-", " ")
    k = re.sub(r"[^a-z0-9+ ]+", " ", k)
    return " ".join(norm_word(w) for w in k.split())


def paper_tokens(p, g) -> dict[str, str]:
    """token -> display form. Token prefixes: kw: keyword, c: concept, t: OpenAlex topic, ax: arXiv category."""
    out: dict[str, str] = {}
    for item in p["keywords"]:
        k, s = (item[0], item[1]) if isinstance(item, list) else (item, 1.0)
        if s is not None and s < g["keyword_min_score"]:
            continue
        n = norm_keyword(k)
        if len(n) >= 2:
            out.setdefault("kw:" + n, clean_title(k))
    for c in p["concepts"]:
        cid, name, level, score = (c + [None] * 4)[:4]
        if level is not None and level >= g["concept_min_level"] and (score or 0) >= g["concept_min_score"]:
            out["c:" + cid] = name
    for i, t in enumerate(p["topics"]):
        if i == 0 or (t.get("score") or 0) >= g["openalex_topic_min_score"]:
            out["t:" + t["id"]] = t["name"]
    for a in p["arxiv"]:
        out["ax:" + a] = a
    return out


def build_metadata(papers, g):
    toks = [paper_tokens(p, g) for p in papers]
    n = len(papers)
    df = Counter(t for d in toks for t in d)
    display: dict[str, Counter] = defaultdict(Counter)
    for d in toks:
        for t, disp in d.items():
            display[t][disp] += 1
    display_form = {t: c.most_common(1)[0][0] for t, c in display.items()}
    max_df = g["token_max_df_share"] * n
    vecs = []
    for d in toks:
        v = {}
        for t in d:
            f = df[t]
            if f < g["token_min_df"] or f > max_df:
                continue
            v[t] = math.log(n / f) * g["metadata_sources"][SOURCE_OF[t.split(":", 1)[0]]]
        norm = math.sqrt(sum(x * x for x in v.values())) or 1.0
        vecs.append({t: x / norm for t, x in v.items()})
    return toks, df, display_form, vecs


def sparse_dot(a: dict, b: dict) -> float:
    if len(a) > len(b):
        a, b = b, a
    return sum(x * b[t] for t, x in a.items() if t in b)


def umap_sigma(dists: np.ndarray, *, target: float | None = None) -> float:
    """Binary search for UMAP smooth-kNN kernel width ``sigma`` matching ``sum(exp(-d / sigma)) == target``."""
    d = np.maximum(np.asarray(dists, dtype=np.float64), 0.0)
    k = len(d)
    if k <= 1 or float(d.max()) <= 1e-12:
        return 1.0
    tgt = float(target) if target is not None else max(math.log2(k), 1.5)
    # Sum is monotonically increasing in sigma; bounded between (#zeros) and k.
    zeros = int(np.sum(d <= 1e-12))
    if tgt <= zeros + 1e-6:
        return 1e-5
    if tgt >= k - 1e-6:
        return 1e3
    lo, hi = 1e-5, 1e3
    for _ in range(40):
        mid = 0.5 * (lo + hi)
        val = float(np.sum(np.exp(-d / mid)))
        if val < tgt:
            lo = mid
        else:
            hi = mid
    return 0.5 * (lo + hi)


def build_graph(E, meta_vecs, g):
    """Build a fuzzy simplicial similarity graph using CSLS kNN, range-scaled metadata fusion, and UMAP sigma."""
    ig, _ = _import_graph_libs()
    n = len(E)
    if g.get("use_csls", True):
        cand_idx, cand_sim = embedding.csls_knn(E, g["candidates"], k_csls=g.get("csls_k", embedding.DEFAULT_CSLS_K))
    else:
        cand_idx, cand_sim = knn(E, g["candidates"])
    k = min(g["neighbours"], cand_idx.shape[1]) if cand_idx.shape[1] else 0
    gm = float(g.get("metadata_weight", 0.0))
    edges: dict[tuple[int, int], float] = {}
    meta_bonus_used = 0
    for i in range(n):
        if k == 0:
            continue
        sim_i = cand_sim[i].astype(np.float64, copy=False)
        if gm > 0.0 and meta_vecs[i]:
            # Scale metadata bonus by the local candidate similarity spread so fusion is invariant to centering/CSLS scale.
            spread = max(float(sim_i[0] - sim_i[-1]), 1e-3)
            md = np.fromiter(
                (sparse_dot(meta_vecs[i], meta_vecs[int(j)]) for j in cand_idx[i]),
                dtype=np.float64,
                count=len(sim_i),
            )
            h = sim_i + gm * spread * md
        else:
            h = sim_i
        order = np.argsort(-h)[:k]
        meta_bonus_used += int(np.sum(order >= k))  # neighbours that only made the cut thanks to metadata
        hs = h[order]
        dists = np.maximum(hs[0] - hs, 0.0)
        sigma = umap_sigma(dists)
        w = np.exp(-dists / sigma)
        for jj, wij in zip(cand_idx[i, order], w):
            a, b = (i, int(jj)) if i < jj else (int(jj), i)
            prev = edges.get((a, b))
            edges[(a, b)] = float(wij) if prev is None else prev + float(wij) - prev * float(wij)
    pairs = np.array(list(edges.keys()), dtype=np.int64) if edges else np.zeros((0, 2), dtype=np.int64)
    weights = np.array(list(edges.values()), dtype=np.float64) if edges else np.zeros(0, dtype=np.float64)
    G = ig.Graph(n=n, edges=pairs.tolist(), directed=False)
    G.es["weight"] = weights.tolist()
    denom = max(n * k, 1)
    return G, pairs, weights, meta_bonus_used / denom


def leiden(G, gamma: float, seed: int) -> np.ndarray:
    """Run Leiden RBConfiguration modularity optimization to full convergence (``n_iterations=-1``)."""
    _, la = _import_graph_libs()
    p = la.find_partition(G, la.RBConfigurationVertexPartition, weights="weight",
                          resolution_parameter=gamma, seed=seed, n_iterations=-1)
    return np.array(p.membership, dtype=np.int64)


def relabel_by_size(labels: np.ndarray) -> np.ndarray:
    _, inv, counts = np.unique(labels, return_inverse=True, return_counts=True)
    order = np.argsort(-counts, kind="stable")
    rank = np.empty_like(order)
    rank[order] = np.arange(len(order))
    return rank[inv]


def merge_small(labels, pairs, weights, E, min_size: int) -> np.ndarray:
    """Merge clusters smaller than min_size, smallest first, into the cluster they share the most edge weight with."""
    labels = relabel_by_size(labels)
    while True:
        K = labels.max() + 1
        sizes = np.bincount(labels, minlength=K)
        small = [c for c in np.argsort(sizes) if sizes[c] < min_size]
        if not small or K == 1:
            return relabel_by_size(labels)
        c = small[0]
        lu, lv = labels[pairs[:, 0]], labels[pairs[:, 1]]
        mask = (lu == c) ^ (lv == c)
        if mask.any():
            other = np.where(lu[mask] == c, lv[mask], lu[mask])
            tw = np.bincount(other, weights=weights[mask], minlength=K)
            target = int(np.argmax(tw))
        else:  # disconnected: nearest L2-normalized centroid direction
            cen = embedding.l2_normalize(E[labels == c].mean(0))
            best, target = -9.0, None
            for d in range(K):
                if d == c:
                    continue
                other_cen = embedding.l2_normalize(E[labels == d].mean(0))
                s = float(other_cen @ cen)
                if s > best:
                    best, target = s, d
        labels = np.where(labels == c, target, labels)
        labels = relabel_by_size(labels)


def contingency(a, b):
    _, ai = np.unique(a, return_inverse=True)
    _, bi = np.unique(b, return_inverse=True)
    M = np.zeros((ai.max() + 1, bi.max() + 1), np.int64)
    np.add.at(M, (ai, bi), 1)
    return M


def ari(a, b) -> float:
    M = contingency(a, b)
    c2 = lambda x: (x * (x - 1) / 2.0).sum()
    idx = c2(M)
    ra, rb = c2(M.sum(1)), c2(M.sum(0))
    tot = c2(np.array([M.sum()]))
    exp = ra * rb / tot if tot else 0
    mx = (ra + rb) / 2
    return float((idx - exp) / (mx - exp)) if mx != exp else 1.0


def mutual_info_metrics(a, b) -> tuple[float, float]:
    """Compute exact Adjusted Mutual Information (AMI) and Variation of Information (VI, in bits)."""
    M = contingency(a, b)
    N = int(M.sum())
    if N <= 1:
        return 1.0, 0.0
    ra = M.sum(axis=1)
    rb = M.sum(axis=0)
    pa = ra / N
    pb = rb / N
    ha = float(-np.sum(pa[pa > 0] * np.log(pa[pa > 0])))
    hb = float(-np.sum(pb[pb > 0] * np.log(pb[pb > 0])))
    nz = M > 0
    pm = M[nz] / N
    outer = np.outer(ra, rb)[nz] / (N * N)
    mi = float(np.sum(pm * np.log(pm / outer)))
    vi_bits = max(0.0, (ha + hb - 2.0 * mi) / math.log(2.0))
    if ha == 0.0 and hb == 0.0:
        return 1.0, 0.0

    # Exact Vinh-Epps-Bailey (2010) hypergeometric expectation E[MI] via log-gamma.
    emi = 0.0
    lg_N = math.lgamma(N + 1)
    for ai_val in ra:
        ai_i = int(ai_val)
        lg_a = math.lgamma(ai_i + 1)
        lg_Na = math.lgamma(N - ai_i + 1)
        for bj_val in rb:
            bj_i = int(bj_val)
            lo = max(1, ai_i + bj_i - N)
            hi = min(ai_i, bj_i)
            if lo > hi:
                continue
            lg_b = math.lgamma(bj_i + 1)
            lg_Nb = math.lgamma(N - bj_i + 1)
            ab = ai_i * bj_i
            for nij in range(lo, hi + 1):
                log_p = (
                    lg_a + lg_b + lg_Na + lg_Nb
                    - lg_N
                    - math.lgamma(nij + 1)
                    - math.lgamma(ai_i - nij + 1)
                    - math.lgamma(bj_i - nij + 1)
                    - math.lgamma(N - ai_i - bj_i + nij + 1)
                )
                emi += (nij / N) * math.log((N * nij) / ab) * math.exp(log_p)
    denom = 0.5 * (ha + hb) - emi
    ami = float((mi - emi) / denom) if denom > 1e-12 else 1.0
    return ami, vi_bits


def best_jaccard(a, b) -> np.ndarray:
    """For each cluster of `a` (labels 0..), the best Jaccard with any cluster of `b`."""
    M = contingency(a, b).astype(float)
    sa, sb = M.sum(1, keepdims=True), M.sum(0, keepdims=True)
    denom = sa + sb - M
    J = np.divide(M, denom, out=np.zeros_like(M), where=denom > 0)
    out = np.zeros(int(a.max()) + 1)
    ua = np.unique(a)
    out[ua] = J.max(1)
    return out


def stability_metrics(G, labels, gamma, pairs_local_fn, runs, share, seed, min_size_fn) -> dict:
    """Re-cluster random subsamples; return mean ARI, AMI, VI (bits), and per-cluster best-Jaccard."""
    rng = np.random.default_rng(seed)
    n = G.vcount()
    aris, amis, vis, per = [], [], [], []
    for r in range(runs):
        sel = np.sort(rng.choice(n, size=int(n * share), replace=False))
        H = G.induced_subgraph(sel.tolist())
        sub = leiden(H, gamma, seed + 1 + r)
        hp, hw, hE = pairs_local_fn(H, sel)
        sub = merge_small(sub, hp, hw, hE, min_size_fn(len(sel)))
        aris.append(ari(labels[sel], sub))
        ami_val, vi_val = mutual_info_metrics(labels[sel], sub)
        amis.append(ami_val)
        vis.append(vi_val)
        jac = np.full(labels.max() + 1, np.nan)
        bj = best_jaccard(labels[sel], sub)
        present = np.unique(labels[sel])
        jac[present] = bj[present]
        per.append(jac)
    return {
        "ari": float(np.mean(aris)),
        "ami": float(np.mean(amis)),
        "vi": float(np.mean(vis)),
        "per_jaccard": np.nanmean(np.vstack(per), axis=0),
    }


def stability(G, labels, gamma, pairs_local_fn, runs, share, seed, min_size_fn):
    """Re-cluster random samples; returns mean ARI and per-cluster mean best-Jaccard."""
    m = stability_metrics(G, labels, gamma, pairs_local_fn, runs, share, seed, min_size_fn)
    return m["ari"], m["per_jaccard"]


def silhouette(E, labels, sample_idx) -> float:
    X = E[sample_idx]
    L = labels[sample_idx]
    D = 1.0 - X @ X.T
    ks = np.unique(L)
    if len(ks) < 2:
        return 0.0
    means = np.stack([D[:, L == k].mean(1) for k in ks], 1)  # n × K mean distance to each cluster
    pos = np.searchsorted(ks, L)
    counts = np.array([(L == k).sum() for k in ks])
    own_n = counts[pos]
    a = means[np.arange(len(L)), pos] * own_n / np.maximum(own_n - 1, 1)  # exclude self (distance 0)
    means[np.arange(len(L)), pos] = np.inf
    b = means.min(1)
    denom = np.maximum(a, b)
    s = np.divide(b - a, denom, out=np.zeros_like(a), where=denom > 0)
    s[own_n <= 1] = 0
    return float(s.mean())


def dirichlet_log_odds_z(m_in: int, n_in: int, m_bg: int, n_bg: int, prior_rate: float, alpha0: float) -> float:
    """Monroe et al. (2008) informative-Dirichlet smoothed log-odds z-score comparing cluster vs rest-of-background."""
    m_rest = max(m_bg - m_in, 0)
    n_rest = max(n_bg - n_in, 0)
    if n_in <= 0 or n_rest <= 0:
        return 0.0
    p0 = min(max(prior_rate, 1e-6), 1.0 - 1e-6)
    a_t = max(alpha0 * p0, 1e-4)
    a_not = max(alpha0 * (1.0 - p0), 1e-4)
    c11 = m_in + a_t
    c10 = max(n_in - m_in, 0) + a_not
    c21 = m_rest + a_t
    c20 = max(n_rest - m_rest, 0) + a_not
    delta = math.log(c11 / c10) - math.log(c21 / c20)
    var = (1.0 / c11) + (1.0 / c10) + (1.0 / c21) + (1.0 / c20)
    return delta / math.sqrt(var)


def cluster_terms(labels, toks, df, n, members=None, top=15, prefix=None):
    """Distinctive tokens per cluster ranked by Monroe et al. (2008) Dirichlet log-odds z-score.

    When ``members`` is a strict subset (subtopic clustering), background rates are computed against
    the parent topic rather than the global corpus so sibling subtopics surface contrasting terms.
    """
    K = labels.max() + 1
    counts = [Counter() for _ in range(K)]
    sizes = np.bincount(labels, minlength=K)
    idx = range(len(labels)) if members is None else members
    use_parent_bg = members is not None and len(members) < n
    parent_df: Counter = Counter()
    for li, i in enumerate(idx):
        c = labels[li]
        for t in toks[i]:
            if prefix is None or t.startswith(prefix):
                counts[c][t] += 1
                if use_parent_bg:
                    parent_df[t] += 1
    bg_df = parent_df if use_parent_bg else df
    bg_n = len(idx) if use_parent_bg else n
    alpha0 = min(50.0, max(5.0, 0.2 * bg_n))
    out = []
    for c in range(K):
        scored = []
        size_c = int(sizes[c])
        for t, m in counts[c].items():
            if m < 3 or size_c <= 0:
                continue
            share = m / size_c
            bg_rate = bg_df[t] / max(bg_n, 1)
            if bg_rate <= 0:
                continue
            lift = share / bg_rate
            if lift <= 1.0:
                continue
            prior_rate = df[t] / max(n, 1)
            z = dirichlet_log_odds_z(m, size_c, int(bg_df[t]), bg_n, prior_rate, alpha0)
            if z > 0.0:
                scored.append((z, t, share, lift))
        scored.sort(reverse=True)
        out.append(scored[:top])
    return out


def distinctness(terms) -> tuple[float, list[float]]:
    sets = [set(t for _, t, _, _ in tl) for tl in terms]
    per = []
    for i, s in enumerate(sets):
        worst = 0.0
        for j, o in enumerate(sets):
            if i != j and (s or o):
                worst = max(worst, len(s & o) / len(s | o))
        per.append(1 - worst)
    return float(np.mean(per)) if per else 0.0, per


def core_agreement(labels, core_single: dict[str, list[int]], pos_of: dict[int, int] | None = None) -> float:
    """Mean over reference fields of the share of its single-field core papers that fall in its modal cluster."""
    vals = []
    for members in core_single.values():
        ls = [labels[pos_of[i]] if pos_of else labels[i] for i in members if pos_of is None or i in pos_of]
        if len(ls) >= 20:
            vals.append(Counter(ls).most_common(1)[0][1] / len(ls))
    return float(np.mean(vals)) if vals else float("nan")


def rank_score(rows, weights, *, min_span: float = 0.01):
    """Noise-floor-aware standardized utility (0..1) across eligible candidates with tie symmetry & Pareto tagging."""
    elig = [r for r in rows if r["eligible"]]
    for r in rows:
        r["score"] = None
        r["pareto"] = False
    if not elig:
        return None
    if len(elig) == 1:
        elig[0]["score"] = 1.0
        elig[0]["pareto"] = True
        return elig[0]

    active_metrics = [m for m, w in weights.items() if w > 0]
    w_sum = sum(weights[m] for m in active_metrics) or 1.0
    for r in elig:
        r["score"] = 0.0

    for m in active_metrics:
        w = weights[m] / w_sum
        raw = np.array([float(r[m]) if (r[m] is not None and r[m] == r[m]) else np.nan for r in elig], dtype=np.float64)
        finite = np.isfinite(raw)
        if not np.any(finite):
            continue
        lo = float(np.min(raw[finite]))
        hi = float(np.max(raw[finite]))
        denom = max(hi - lo, min_span)
        for r, v in zip(elig, raw):
            u = 0.0 if not math.isfinite(v) else (v - lo) / denom
            r["score"] += w * float(u)

    # Mark Pareto-undominated eligible resolutions across all active finite metrics.
    for i, ri in enumerate(elig):
        dominated = False
        for j, rj in enumerate(elig):
            if i == j:
                continue
            all_ge = True
            any_gt = False
            for m in active_metrics:
                vi, vj = ri[m], rj[m]
                if (vi is None or vi != vi) or (vj is None or vj != vj):
                    continue
                if vj < vi - 1e-12:
                    all_ge = False
                    break
                if vj > vi + 1e-12:
                    any_gt = True
            if all_ge and any_gt:
                dominated = True
                break
        ri["pareto"] = not dominated

    return max(elig, key=lambda r: (round(r["score"], 12), r["stability"]))


def scan_level(G, members, E_all, toks, df, n_all, core_single, cfg_level, stab_cfg, seed,
               min_size, count_range, max_share, label, log_fn=None):
    """Cluster the graph G (whose vertex i is paper members[i]) over the resolution grid; return chosen labels + scan."""
    E = E_all[members]
    n = len(members)
    rng = np.random.default_rng(seed)
    sample = np.sort(rng.choice(n, size=min(n, 3000), replace=False))
    pos_of = {int(m): i for i, m in enumerate(members)}
    edge_list = np.array(G.get_edgelist(), dtype=np.int64) if G.ecount() else np.zeros((0, 2), np.int64)
    edge_w = np.array(G.es["weight"], dtype=np.float64) if G.ecount() else np.zeros(0)

    def local(H, sel):
        el = np.array(H.get_edgelist(), dtype=np.int64) if H.ecount() else np.zeros((0, 2), np.int64)
        return el, np.array(H.es["weight"], dtype=np.float64) if H.ecount() else np.zeros(0), E[sel]

    rows, partitions = [], {}
    for gamma in cfg_level["resolutions"]:
        t0 = time.time()
        lab = merge_small(leiden(G, gamma, seed), edge_list, edge_w, E, min_size)
        K = int(lab.max()) + 1
        sizes = np.bincount(lab)
        row = {"resolution": gamma, "clusters": K, "largest_share": float(sizes.max() / n),
               "smallest": int(sizes.min())}
        lo, hi = count_range
        row["eligible"] = lo <= K <= hi and (max_share is None or row["largest_share"] <= max_share)
        if K >= 2 and (row["eligible"] or K <= hi * 1.5):
            sm = stability_metrics(
                G, lab, gamma, local, stab_cfg["runs"], stab_cfg["sample_share"], seed + 100,
                lambda m: max(2, int(min_size * m / n)),
            )
            st, per = sm["ari"], sm["per_jaccard"]
            terms = cluster_terms(lab, toks, df, n_all, members=members)
            dist, _ = distinctness(terms)
            row.update({
                "stability": st,
                "stability_ami": sm["ami"],
                "stability_vi": sm["vi"],
                "distinctness": dist,
                "coherence": silhouette(E, lab, sample),
                "core_agreement": core_agreement(lab, core_single, pos_of) if core_single else float("nan"),
            })
            partitions[gamma] = (lab, per)
        else:
            row.update({
                "stability": float("nan"), "stability_ami": float("nan"), "stability_vi": float("nan"),
                "distinctness": float("nan"), "coherence": float("nan"), "core_agreement": float("nan"),
            })
            row["eligible"] = False
        row["seconds"] = round(time.time() - t0, 1)
        rows.append(row)
        if log_fn:
            log_fn(
                f"  {label} γ={gamma:<5} → {K:>3} clusters, largest {row['largest_share']:.0%}, "
                f"ARI {row['stability']:.3f}, AMI {row['stability_ami']:.3f}, VI {row['stability_vi']:.2f}b, "
                f"distinct {row['distinctness']:.3f}, sil {row['coherence']:.3f}, core {row['core_agreement']:.3f}"
                f"{'' if row['eligible'] else '  (out of range)'}  [{row['seconds']}s]"
            )
    best = rank_score(rows, cfg_level["weights"])
    if best is None:
        lo, hi = count_range
        cands = [r for r in rows if r["resolution"] in partitions]
        if not cands:
            return np.zeros(n, np.int64), np.ones(1), rows, None
        best = min(cands, key=lambda r: (max(lo - r["clusters"], r["clusters"] - hi, 0), -r["stability"]))
    for r in rows:
        r["chosen"] = r is best
    lab, per = partitions[best["resolution"]]
    return lab, per, rows, best["resolution"]
