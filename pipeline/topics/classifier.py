"""Two-stage calibrated subtopic scoring, stratified nested CV, threshold tuning, and hardware-platform detection."""
from __future__ import annotations

import re
from collections import defaultdict

import numpy as np

from pipeline.core import embedding
from pipeline.topics.data import paper_texts, probe_hits

FEATURES = ['sim_c', 'paper_z', 'sub_z', 'margin', 'knn', 'rule', 'rule_abs']
OOD_FEATURES = ['max_sim', 'max_sub_z', 'top_margin', 'energy', 'neg_entropy', 'max_knn', 'any_rule']
SCOPE_EXTRA_FEATURES = ['any_platform', 'has_quant_ph', 'oa_core_primary', 'oa_core_any', 'oa_core_score']
SCOPE_FEATURES = OOD_FEATURES + SCOPE_EXTRA_FEATURES + ['ood_contrast']
K_NN = 15
CSLS_K = embedding.DEFAULT_CSLS_K
SEED_TRIM = 0.2
L2 = 1.0
L2_OOD = 2.0
L2_ALPHA = 4.0
ENERGY_TEMP = 0.1

# Lowest "no topic" cut-off the threshold search may pick on calibrated unweighted probabilities.
TAU_MIN_FLOOR = 0.15
# Minimum true-QIST recall on held-out/OOF general-venue papers when tuning the serving scope gate.
DEFAULT_MIN_SCOPE_RECALL = 0.95


def answer_key_in_scope(paper: dict) -> bool:
    """Explicit boolean 'in_scope' if provided, else True whenever at least one topic/subtopic label is present."""
    if 'in_scope' in paper and paper['in_scope'] is not None:
        return bool(paper['in_scope'])
    return bool(paper.get('labels'))


def _oa_short_id(raw_id) -> str:
    if not raw_id:
        return ''
    return str(raw_id).rstrip('/').split('/')[-1].strip()


def subtopic_table(tax) -> list[dict]:
    subs = []
    for T in tax['topics']:
        for S in T['subtopics']:
            subs.append({
                'id': f"{T['id']}/{S['id']}",
                'topic': T['id'],
                'name': S['name'],
                'rx': re.compile(S['rules']['keywords'], re.I),
            })
    return subs


def _compute_ood_matrix(
    sim_c: np.ndarray,
    sub_z: np.ndarray,
    margin: np.ndarray,
    knn_share: np.ndarray,
    rule: np.ndarray,
    rule_abs: np.ndarray,
    temp: float = ENERGY_TEMP,
) -> np.ndarray:
    """Build positively-oriented paper-level OOD features (higher = more likely in-scope)."""
    n, m = sim_c.shape
    out = np.zeros((n, len(OOD_FEATURES)), dtype=np.float32)
    if n == 0 or m == 0:
        return out
    sim64 = sim_c.astype(np.float64)
    mx = sim64.max(axis=1)
    # Liu et al. (2020) energy score T * logsumexp(sim_c / T) and normalized negative entropy.
    scaled = (sim64 - mx[:, None]) / temp
    ex = np.exp(scaled)
    sum_ex = ex.sum(axis=1)
    energy = mx + temp * np.log(np.maximum(sum_ex, 1e-12))
    if m > 1:
        probs = ex / np.maximum(sum_ex[:, None], 1e-12)
        entropy = -(probs * np.log(np.maximum(probs, 1e-12))).sum(axis=1)
        neg_entropy = -entropy / np.log(float(m))
        top_margin = margin.max(axis=1)
    else:
        neg_entropy = np.zeros(n, dtype=np.float64)
        top_margin = np.zeros(n, dtype=np.float32)

    any_rule = np.maximum(
        rule.any(axis=1).astype(np.float32),
        0.5 * rule_abs.any(axis=1).astype(np.float32),
    )
    out[:, 0] = mx.astype(np.float32)
    out[:, 1] = sub_z.max(axis=1).astype(np.float32)
    out[:, 2] = top_margin.astype(np.float32)
    out[:, 3] = energy.astype(np.float32)
    out[:, 4] = neg_entropy.astype(np.float32)
    out[:, 5] = knn_share.max(axis=1).astype(np.float32)
    out[:, 6] = any_rule
    return out


def build_features(
    papers,
    E,
    subs,
    log_fn=None,
    *,
    geometry: dict | None = None,
    d0: int = embedding.DEFAULT_D0,
    csls_k: int = CSLS_K,
) -> tuple[dict, np.ndarray, list[str]]:
    """Build orthogonalized centered per-(paper, subtopic) features and paper-level OOD features.

    Uses corpus All-but-the-Top centering, exact O(1) leave-one-out seed centroids (removing seed
    self-inclusion leakage), and CSLS kNN neighbor voting.
    Returns ``(features_dict, seed_counts, main_texts)``.
    """
    n, m = len(papers), len(subs)
    main, abst = paper_texts(papers)
    if log_fn:
        log_fn('Keyword rules…')
    rule = np.zeros((n, m), bool)
    rule_abs = np.zeros((n, m), bool)
    for j, s in enumerate(subs):
        rx = s['rx']
        for i in range(n):
            if rx.search(main[i]):
                rule[i, j] = True
            elif abst[i] and rx.search(abst[i]):
                rule_abs[i, j] = True

    arr_E = np.asarray(E, dtype=np.float32)
    dim = arr_E.shape[1] if arr_E.ndim == 2 and arr_E.shape[0] else 0
    if n > 0 and dim > 0:
        geom = geometry if geometry is not None else embedding.fit_geometry(arr_E, d0=d0)
        Ec = embedding.transform_embeddings(arr_E, geom, normalize=True)
    else:
        geom = geometry if geometry is not None else embedding.fit_geometry(np.zeros((0, dim), np.float32), d0=0)
        Ec = np.zeros((n, dim), dtype=np.float32)

    if log_fn:
        log_fn('Seeds and leave-one-out centres…')
    seeds = rule
    C = np.zeros((m, dim), np.float32)
    seed_final = np.zeros((n, m), bool)
    seed_indices: list[np.ndarray] = []
    seed_sums: list[np.ndarray | None] = []
    Ec64 = Ec.astype(np.float64) if n and dim else np.zeros((n, dim), dtype=np.float64)

    for j in range(m):
        idx = np.where(seeds[:, j])[0]
        if len(idx) == 0:
            idx = np.where(rule_abs[:, j])[0]
        if len(idx) == 0 or dim == 0:
            seed_indices.append(np.zeros(0, dtype=np.int64))
            seed_sums.append(None)
            continue
        c = Ec64[idx].mean(axis=0)
        c /= np.linalg.norm(c) + 1e-12
        if len(idx) > 40:
            s_ = Ec64[idx] @ c
            keep = idx[s_ >= np.quantile(s_, SEED_TRIM)]
            idx = keep
        S_j = Ec64[idx].sum(axis=0)
        norm_S = float(np.linalg.norm(S_j))
        if norm_S > 1e-12:
            C[j] = (S_j / norm_S).astype(np.float32)
        seed_final[idx, j] = True
        seed_indices.append(idx)
        seed_sums.append(S_j)

    sim_c = (Ec @ C.T).astype(np.float32) if (m and n and dim) else np.zeros((n, m), np.float32)
    # Vectorized O(1) leave-one-out correction so seed papers never dot against their own vector.
    for j in range(m):
        idx = seed_indices[j]
        S_j = seed_sums[j]
        if S_j is None or len(idx) == 0:
            continue
        if len(idx) == 1:
            sim_c[idx[0], j] = 0.0
            continue
        Ei = Ec64[idx]
        ei_norm2 = np.sum(Ei * Ei, axis=1)
        dot_i = Ei @ S_j
        norm_S2 = float(np.dot(S_j, S_j))
        num = dot_i - ei_norm2
        den = np.sqrt(np.maximum(norm_S2 - 2.0 * dot_i + ei_norm2, 0.0))
        loo = np.where(den > 1e-9, num / np.maximum(den, 1e-9), 0.0)
        sim_c[idx, j] = np.clip(loo, -1.0, 1.0).astype(np.float32)

    if n > 0 and m > 1:
        p_mu = sim_c.mean(axis=1, keepdims=True)
        p_sd = sim_c.std(axis=1, keepdims=True)
        paper_z = ((sim_c - p_mu) / (p_sd + 1e-3)).astype(np.float32)

        rows_idx = np.arange(n)
        top1_idx = np.argmax(sim_c, axis=1)
        top1_val = sim_c[rows_idx, top1_idx]
        tmp = sim_c.copy()
        tmp[rows_idx, top1_idx] = -np.inf
        top2_val = tmp.max(axis=1)
        margin = (sim_c - top1_val[:, None]).astype(np.float32)
        margin[rows_idx, top1_idx] = (top1_val - top2_val).astype(np.float32)
    else:
        paper_z = np.zeros((n, m), dtype=np.float32)
        margin = np.zeros((n, m), dtype=np.float32)

    if n > 1 and m > 0:
        s_mu = sim_c.mean(axis=0, keepdims=True)
        s_sd = sim_c.std(axis=0, keepdims=True)
        sub_z = ((sim_c - s_mu) / (s_sd + 1e-3)).astype(np.float32)
    else:
        sub_z = np.zeros((n, m), dtype=np.float32)

    if log_fn:
        log_fn('Nearest neighbours (CSLS)…')
    nb, _ = embedding.csls_knn(Ec, K_NN, k_csls=csls_k) if dim else (np.zeros((n, 0), np.int32), np.zeros((n, 0), np.float32))
    knn_share = seed_final[nb].mean(axis=1).astype(np.float32) if nb.shape[1] else np.zeros((n, m), np.float32)

    ood = _compute_ood_matrix(sim_c, sub_z, margin, knn_share, rule, rule_abs)
    F = {
        'sim_c': sim_c,
        'paper_z': paper_z,
        'sub_z': sub_z,
        'margin': margin,
        'knn': knn_share,
        'rule': rule.astype(np.float32),
        'rule_abs': rule_abs.astype(np.float32),
        'ood': ood,
        'Ec': Ec,
        'geometry': geom,
    }
    return F, seed_final.sum(0), main


def stack(F, rows):
    return np.stack([F[f][rows] for f in FEATURES], -1)  # (len(rows), m, d)


def ood_stack(F, rows):
    return np.asarray(F['ood'][rows], dtype=np.float32)  # (len(rows), len(OOD_FEATURES))


class Scaler:
    def fit(self, X):
        arr = np.asarray(X, dtype=np.float64)
        self.mu = arr.mean(0)
        self.sd = arr.std(0) + 1e-6
        return self

    def __call__(self, X):
        return (np.asarray(X, dtype=np.float64) - self.mu) / self.sd


def _penalized_nll(Xb: np.ndarray, y: np.ndarray, w_sample: np.ndarray, w: np.ndarray, pen: np.ndarray) -> float:
    z = Xb @ w
    loss = float(np.sum(w_sample * (np.logaddexp(0.0, z) - y * z)))
    reg = 0.5 * float(np.sum(pen * (w * w)))
    return loss + reg


def _cholesky_solve(H: np.ndarray, g: np.ndarray) -> np.ndarray:
    """Solve SPD system ``H @ step = g`` via Cholesky with adaptive diagonal jitter fallback."""
    dim = H.shape[0]
    if dim == 0:
        return np.zeros(0, dtype=np.float64)
    H_sym = 0.5 * (H + H.T)
    diag_scale = max(float(np.mean(np.diag(H_sym))), 1.0)
    jitter = 0.0
    for _ in range(8):
        try:
            A = H_sym if jitter == 0.0 else (H_sym + np.eye(dim, dtype=np.float64) * jitter)
            L = np.linalg.cholesky(A)
            tmp = np.linalg.solve(L, g)
            return np.linalg.solve(L.T, tmp)
        except np.linalg.LinAlgError:
            jitter = (1e-8 * diag_scale) if jitter == 0.0 else (jitter * 10.0)
    return np.linalg.lstsq(H_sym + np.eye(dim, dtype=np.float64) * jitter, g, rcond=None)[0]


def fit_logistic(
    X,
    y,
    w_sample=None,
    l2: float = L2,
    iters: int = 50,
    penalty_vec: np.ndarray | None = None,
    non_negative_idx: list[int] | tuple[int, ...] | None = None,
    tol: float = 1e-6,
) -> np.ndarray:
    """Damped Armijo Newton-Raphson with Cholesky SPD solve for L2-regularised logistic regression.

    Supports custom diagonal penalties ``penalty_vec`` (length ``1 + X.shape[1]``) and optional
    non-negativity box constraints ``non_negative_idx`` via Bertsekas projected Newton.
    """
    X_arr = np.asarray(X, dtype=np.float64)
    y_arr = np.asarray(y, dtype=np.float64)
    n = len(X_arr)
    p_dim = (X_arr.shape[1] if X_arr.ndim == 2 else 0) + 1
    w = np.zeros(p_dim, dtype=np.float64)
    if n == 0:
        return w

    sw = np.ones(n, dtype=np.float64) if w_sample is None else np.asarray(w_sample, dtype=np.float64)
    sw_pos = float(np.sum(sw * y_arr))
    sw_neg = float(np.sum(sw * (1.0 - y_arr)))
    if sw_pos <= 0.0 or sw_neg <= 0.0:
        # Jeffreys-smoothed constant intercept avoids infinite MLE divergence on single-class labels.
        w[0] = float(np.log((sw_pos + 0.5) / (sw_neg + 0.5)))
        return w

    Xb = np.hstack([np.ones((n, 1), dtype=np.float64), X_arr])
    if penalty_vec is None:
        pen = np.full(p_dim, float(l2), dtype=np.float64)
        pen[0] = 0.0
    else:
        pen = np.asarray(penalty_vec, dtype=np.float64)
        if pen.shape != (p_dim,):
            raise ValueError(f"penalty_vec length {pen.shape} != expected {(p_dim,)}")

    nn_mask = np.zeros(p_dim, dtype=bool)
    if non_negative_idx:
        nn_mask[list(non_negative_idx)] = True
    has_box = bool(nn_mask.any())

    obj = _penalized_nll(Xb, y_arr, sw, w, pen)
    c1 = 1e-4

    for _ in range(iters):
        z = np.clip(Xb @ w, -500.0, 500.0)
        p = 1.0 / (1.0 + np.exp(-z))
        g = Xb.T @ ((p - y_arr) * sw) + pen * w

        if has_box:
            binding = nn_mask & (w <= 1e-12) & (g > 0.0)
            free = ~binding
            pg = np.where(binding, 0.0, g)
            if float(np.max(np.abs(pg))) < tol:
                break
        else:
            free = np.ones(p_dim, dtype=bool)
            pg = g
            if float(np.max(np.abs(g))) < tol:
                break

        weight_h = np.maximum(p * (1.0 - p), 1e-12) * sw
        H = (Xb * weight_h[:, None]).T @ Xb
        H[np.diag_indices(p_dim)] += pen

        step = np.zeros(p_dim, dtype=np.float64)
        if free.any():
            step[free] = _cholesky_solve(H[np.ix_(free, free)], g[free])

        if has_box:
            w_eps = w - 1e-6 * step
            w_eps[nn_mask] = np.maximum(w_eps[nn_mask], 0.0)
            if float(np.dot(g, w - w_eps)) <= 0.0:
                diag_h = np.maximum(np.diag(H), 1e-6)
                step = np.where(free, g / diag_h, 0.0)
        else:
            if float(np.dot(g, step)) <= 0.0:
                diag_h = np.maximum(np.diag(H), 1e-6)
                step = g / diag_h

        def _backtrack(direction: np.ndarray) -> tuple[bool, np.ndarray, float, float]:
            alpha = 1.0
            for _ in range(30):
                w_try = w - alpha * direction
                if has_box:
                    w_try[nn_mask] = np.maximum(w_try[nn_mask], 0.0)
                diff = w - w_try
                dec = float(np.dot(g, diff))
                if dec > 0.0:
                    obj_try = _penalized_nll(Xb, y_arr, sw, w_try, pen)
                    if np.isfinite(obj_try) and obj_try <= obj - c1 * dec:
                        return True, w_try, obj_try, float(np.max(np.abs(diff)))
                alpha *= 0.5
            return False, w, obj, 0.0

        accepted, w_next, obj_next, max_move = _backtrack(step)
        if not accepted and has_box:
            diag_h = np.maximum(np.diag(H), 1e-6)
            accepted, w_next, obj_next, max_move = _backtrack(np.where(free, g / diag_h, 0.0))
        if not accepted:
            break
        w = w_next
        obj = obj_next
        if max_move < tol and float(np.max(np.abs(pg))) < 1e-4:
            break
    return w


def predict(w, X):
    X_arr = np.asarray(X, dtype=np.float64)
    Xb = np.concatenate([np.ones(X_arr.shape[:-1] + (1,), dtype=np.float64), X_arr], -1)
    return 1.0 / (1.0 + np.exp(-np.clip(Xb @ w, -500.0, 500.0)))


def fit_ood_gate(
    OOD_X: np.ndarray,
    y_scope: np.ndarray,
    *,
    l2: float = L2_OOD,
    monotone: bool = True,
) -> dict:
    """Stage-1 paper-level in-scope gate P(in_scope | paper)."""
    X_arr = np.asarray(OOD_X, dtype=np.float64)
    y_arr = np.asarray(y_scope, dtype=np.float64)
    scaler = Scaler().fit(X_arr) if len(X_arr) else Scaler().fit(np.zeros((1, len(OOD_FEATURES))))
    nn_idx = list(range(1, 1 + X_arr.shape[1])) if (monotone and X_arr.ndim == 2) else None
    w = fit_logistic(scaler(X_arr), y_arr, w_sample=None, l2=l2, non_negative_idx=nn_idx)
    return {
        'w': w,
        'mu': scaler.mu,
        'sd': scaler.sd,
        'features': list(OOD_FEATURES),
        'l2': float(l2),
        'monotone': bool(monotone),
    }


def predict_ood(ood_model: dict, OOD_X: np.ndarray) -> np.ndarray:
    """Predict P(in_scope | paper) in [0, 1] for each paper."""
    X_arr = np.asarray(OOD_X, dtype=np.float64)
    if len(X_arr) == 0:
        return np.zeros(0, dtype=np.float64)
    Xs = (X_arr - ood_model['mu']) / ood_model['sd']
    return predict(ood_model['w'], Xs)


def fit_conditional_model(
    X: np.ndarray,
    Y: np.ndarray,
    M: np.ndarray,
    *,
    in_scope: np.ndarray | None = None,
    l2: float = L2,
    l2_alpha: float = L2_ALPHA,
) -> dict:
    """Stage-2 unweighted L2 conditional subtopic model with Empirical-Bayes per-subtopic random intercepts."""
    X_arr = np.asarray(X, dtype=np.float64)
    Y_arr = np.asarray(Y, dtype=np.float64)
    M_arr = np.asarray(M, dtype=np.float64)
    n, m, d = X_arr.shape

    if in_scope is None:
        scope_mask = (Y_arr.sum(axis=1) > 0) | (M_arr.min(axis=1) == 0) if m > 0 else np.ones(n, dtype=bool)
    else:
        scope_mask = np.asarray(in_scope, dtype=bool)

    if not scope_mask.any():
        scope_mask = np.ones(n, dtype=bool)

    X_in = X_arr[scope_mask]
    Y_in = Y_arr[scope_mask]
    M_in = M_arr[scope_mask]
    n_in = len(X_in)

    flatX = X_in.reshape(-1, d)
    flatY = Y_in.reshape(-1)
    flatM = M_in.reshape(-1)
    sub_idx = np.tile(np.arange(m, dtype=np.int64), n_in)
    keep = flatM > 0

    if not keep.any() or m == 0:
        return {
            'bias': 0.0,
            'w': np.zeros(d, dtype=np.float64),
            'alpha': np.zeros(m, dtype=np.float64),
            'mu': np.zeros(d, dtype=np.float64),
            'sd': np.ones(d, dtype=np.float64),
            'features': list(FEATURES),
            'l2': float(l2),
            'l2_alpha': float(l2_alpha),
        }

    scaler = Scaler().fit(flatX[keep])
    Xs = scaler(flatX[keep])
    kept_sub = sub_idx[keep]
    n_kept = len(Xs)
    design = np.zeros((n_kept, d + m), dtype=np.float64)
    design[:, :d] = Xs
    design[np.arange(n_kept), d + kept_sub] = 1.0

    pen = np.empty(1 + d + m, dtype=np.float64)
    pen[0] = 0.0
    pen[1:1 + d] = float(l2)
    pen[1 + d:] = float(l2_alpha)

    w_full = fit_logistic(design, flatY[keep], w_sample=None, penalty_vec=pen)
    return {
        'bias': float(w_full[0]),
        'w': w_full[1:1 + d].copy(),
        'alpha': w_full[1 + d:].copy(),
        'mu': scaler.mu.copy(),
        'sd': scaler.sd.copy(),
        'features': list(FEATURES),
        'l2': float(l2),
        'l2_alpha': float(l2_alpha),
    }


def predict_conditional(cond_model: dict, X: np.ndarray) -> np.ndarray:
    """Predict conditional probabilities P(Y_ij = 1 | in_scope, x_ij) of shape (n, m)."""
    X_arr = np.asarray(X, dtype=np.float64)
    if X_arr.ndim != 3 or X_arr.shape[0] == 0 or X_arr.shape[1] == 0:
        return np.zeros(X_arr.shape[:2], dtype=np.float64)
    Xs = (X_arr - cond_model['mu']) / cond_model['sd']
    logits = cond_model['bias'] + Xs @ cond_model['w'] + cond_model['alpha'][None, :]
    return 1.0 / (1.0 + np.exp(-np.clip(logits, -500.0, 500.0)))


def fit_two_stage_model(
    X: np.ndarray,
    OOD_X: np.ndarray,
    Y: np.ndarray,
    M: np.ndarray,
    key_papers: list[dict],
    *,
    l2: float = L2,
    l2_ood: float = L2_OOD,
    l2_alpha: float = L2_ALPHA,
) -> dict:
    """Fit coupled Stage-1 OOD gate + Stage-2 unweighted Empirical-Bayes conditional classifier."""
    y_scope = np.array([1.0 if p.get('labels') else 0.0 for p in key_papers], dtype=np.float64)
    ood_model = fit_ood_gate(OOD_X, y_scope, l2=l2_ood, monotone=True)
    cond_model = fit_conditional_model(X, Y, M, in_scope=(y_scope > 0.5), l2=l2, l2_alpha=l2_alpha)
    return {'ood': ood_model, 'conditional': cond_model}


def predict_two_stage(model: dict, X: np.ndarray, OOD_X: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Return ``(P_joint, P_scope, P_cond)`` where ``P_joint = P_scope[:, None] * P_cond``."""
    P_scope = predict_ood(model['ood'], OOD_X)
    P_cond = predict_conditional(model['conditional'], X)
    P_joint = P_scope[:, None] * P_cond if P_cond.ndim == 2 else P_cond
    return P_joint, P_scope, P_cond


def stratified_multilabel_folds(
    Y: np.ndarray,
    n_folds: int = 5,
    seed: int = 7,
    *,
    in_scope: np.ndarray | None = None,
) -> np.ndarray:
    """Sechidis et al. (2011) iterative multi-label stratification, including a virtual 'no-topic' class."""
    Y_arr = np.asarray(Y)
    n = Y_arr.shape[0]
    if n == 0:
        return np.zeros(0, dtype=np.int64)
    k = max(1, min(int(n_folds), n))
    if k == 1:
        return np.zeros(n, dtype=np.int64)

    Y_bin = (Y_arr > 0).astype(np.int8) if Y_arr.ndim == 2 else np.zeros((n, 0), dtype=np.int8)
    if in_scope is not None:
        no_topic = (~np.asarray(in_scope, dtype=bool)).astype(np.int8)[:, None]
        topic_only = (np.asarray(in_scope, dtype=bool) & (Y_bin.sum(axis=1) == 0)).astype(np.int8)[:, None]
        extra = [no_topic] + ([topic_only] if topic_only.any() else [])
    else:
        no_topic = (Y_bin.sum(axis=1) == 0).astype(np.int8)[:, None]
        extra = [no_topic]
    Y_aug = np.hstack([Y_bin, *extra])

    rng = np.random.default_rng(seed)
    folds = np.full(n, -1, dtype=np.int64)
    c_fold = np.full(k, n / float(k), dtype=np.float64)
    c_label = np.outer(np.full(k, 1.0 / float(k)), Y_aug.sum(axis=0).astype(np.float64))
    unassigned = np.ones(n, dtype=bool)

    while unassigned.any():
        rem = Y_aug[unassigned].sum(axis=0)
        pos_labels = np.where(rem > 0)[0]
        if len(pos_labels) == 0:
            break
        min_rem = rem[pos_labels].min()
        rarest = pos_labels[rem[pos_labels] == min_rem]
        j = int(rng.choice(rarest))
        cand = np.where(unassigned & (Y_aug[:, j] > 0))[0]
        cand = rng.permutation(cand)
        for i in cand:
            des = c_label[:, j]
            best_des = des.max()
            top_f = np.where(des >= best_des - 1e-9)[0]
            if len(top_f) > 1:
                best_cap = c_fold[top_f].max()
                top_f = top_f[c_fold[top_f] >= best_cap - 1e-9]
            f = int(rng.choice(top_f)) if len(top_f) > 1 else int(top_f[0])
            folds[i] = f
            unassigned[i] = False
            c_fold[f] -= 1.0
            active = Y_aug[i] > 0
            c_label[f, active] -= 1.0

    # Any safety leftovers (should not occur because every paper has at least one column in Y_aug).
    for i in np.where(unassigned)[0]:
        f = int(np.argmax(c_fold))
        folds[i] = f
        c_fold[f] -= 1.0
    return folds


def oof_two_stage_predictions(
    X: np.ndarray,
    OOD_X: np.ndarray,
    Y: np.ndarray,
    M: np.ndarray,
    key_papers: list[dict],
    *,
    n_folds: int = 5,
    seed: int = 7,
    l2: float = L2,
    l2_ood: float = L2_OOD,
    l2_alpha: float = L2_ALPHA,
) -> tuple[np.ndarray, np.ndarray]:
    """Generate stratified out-of-fold ``(P_joint_oof, P_scope_oof)`` for leakage-free threshold tuning."""
    n, m = Y.shape
    if n < 2:
        mod = fit_two_stage_model(X, OOD_X, Y, M, key_papers, l2=l2, l2_ood=l2_ood, l2_alpha=l2_alpha)
        Pj, Ps, _ = predict_two_stage(mod, X, OOD_X)
        return Pj, Ps

    k = min(int(n_folds), n)
    in_scope = np.array([bool(p.get('labels')) for p in key_papers], dtype=bool)
    folds = stratified_multilabel_folds(Y, n_folds=k, seed=seed, in_scope=in_scope)
    P_oof = np.zeros((n, m), dtype=np.float64)
    P_scope_oof = np.zeros(n, dtype=np.float64)
    for f in range(k):
        tr = folds != f
        te = folds == f
        if not te.any() or not tr.any():
            continue
        tr_papers = [key_papers[i] for i in np.where(tr)[0]]
        mod = fit_two_stage_model(X[tr], OOD_X[tr], Y[tr], M[tr], tr_papers, l2=l2, l2_ood=l2_ood, l2_alpha=l2_alpha)
        Pj, Ps, _ = predict_two_stage(mod, X[te], OOD_X[te])
        P_oof[te] = Pj
        P_scope_oof[te] = Ps
    return P_oof, P_scope_oof


def label_matrix(key_papers, subs):
    """y (len, m) in {0,1}; mask (len, m): 0 where a pair is ambiguous (paper labelled with the topic only)."""
    sid = {s['id']: j for j, s in enumerate(subs)}
    m = len(subs)
    Y = np.zeros((len(key_papers), m), np.float32)
    M = np.ones((len(key_papers), m), np.float32)
    for r, p in enumerate(key_papers):
        for l in p['labels']:
            if '/' in l:
                Y[r, sid[l]] = 1
            else:  # topic-only label: subtopics of that topic are unknown, not negative
                for j, s in enumerate(subs):
                    if s['topic'] == l:
                        M[r, j] = 0
    # Explicit subtopic labels always remain evaluated even if a paper also carries the parent topic id.
    M[Y == 1] = 1
    return Y, M


def assign(P, tau, tau_min, P_scope=None, tau_scope=None):
    """Boolean (n, m): in-scope papers get every subtopic with P >= tau and at least their best if >= tau_min."""
    if len(P) == 0 or P.shape[1] == 0:
        return np.zeros(P.shape, bool)
    A = P >= tau
    best = P.argmax(1)
    ok = P[np.arange(len(P)), best] >= tau_min
    if P_scope is not None and tau_scope is not None:
        ok = ok & (np.asarray(P_scope) >= tau_scope)
    A[np.arange(len(P))[ok], best[ok]] = True
    A[~ok] = False
    return A


def prf(tp, fp, fn):
    p = tp / (tp + fp) if tp + fp else 0.0
    r = tp / (tp + fn) if tp + fn else 0.0
    return p, r, (2 * p * r / (p + r) if p + r else 0.0)


def calibration_metrics(P: np.ndarray, Y: np.ndarray, M: np.ndarray, n_bins: int = 10) -> dict[str, float]:
    """Compute Brier score and uniform-bin Expected Calibration Error (ECE) over unmasked pairs."""
    mask = np.asarray(M) > 0
    if not mask.any():
        return {'brier': 0.0, 'ece': 0.0}
    p = np.clip(np.asarray(P, dtype=np.float64)[mask], 0.0, 1.0)
    y = np.asarray(Y, dtype=np.float64)[mask]
    brier = float(np.mean((p - y) ** 2))
    bins = np.minimum((p * n_bins).astype(np.int64), n_bins - 1)
    n = float(len(p))
    ece = 0.0
    for b in range(n_bins):
        in_bin = bins == b
        cnt = int(in_bin.sum())
        if cnt:
            ece += (cnt / n) * abs(float(p[in_bin].mean()) - float(y[in_bin].mean()))
    return {'brier': brier, 'ece': float(ece)}


def evaluate(A, P, Y, M, subs, key_papers):
    tp = ((A == 1) & (Y == 1) & (M == 1)).sum()
    fp = ((A == 1) & (Y == 0) & (M == 1)).sum()
    fn = ((A == 0) & (Y == 1) & (M == 1)).sum()
    sub_prf = prf(tp, fp, fn)
    ttp = tfp = tfn = 0
    top1_sub = top1_topic = 0
    none_tp = none_fp = none_fn = 0
    for r, p in enumerate(key_papers):
        true_t = {l.split('/')[0] for l in p['labels']}
        pred_t = {subs[j]['topic'] for j in np.where(A[r])[0]}
        ttp += len(true_t & pred_t)
        tfp += len(pred_t - true_t)
        tfn += len(true_t - pred_t)
        if A[r].any():
            b = int(np.argmax(np.where(A[r], P[r], -1)))
            top1_sub += subs[b]['id'] in p['labels']
            top1_topic += subs[b]['topic'] in true_t
        none_true, none_pred = not p['labels'], not A[r].any()
        none_tp += none_true and none_pred
        none_fp += none_pred and not none_true
        none_fn += none_true and not none_pred
    n = max(len(key_papers), 1)
    labels_per = float(A.sum(1).mean()) if len(A) else 0.0
    cal = calibration_metrics(P, Y, M)
    return {
        'subtopic_prf': sub_prf,
        'topic_prf': prf(ttp, tfp, tfn),
        'top1_subtopic': top1_sub / n,
        'top1_topic': top1_topic / n,
        'no_topic_prf': prf(none_tp, none_fp, none_fn),
        'labels_per_paper': labels_per,
        'brier': cal['brier'],
        'ece': cal['ece'],
    }


def _fast_f1(tp: int, fp: int, fn: int) -> float:
    denom = 2 * tp + fp + fn
    return (2.0 * tp / denom) if denom else 0.0


def _search_thresholds(
    P: np.ndarray,
    Y: np.ndarray,
    M: np.ndarray,
    subs: list[dict],
    key_papers: list[dict],
    *,
    tau_min_floor: float,
    P_scope: np.ndarray | None = None,
) -> tuple[float, float, float, float | None, dict]:
    """Vectorized exact search over (tau, tau_min[, tau_scope]) maximizing the composite F1 objective."""
    n, m = P.shape if P.ndim == 2 else (0, 0)
    if n == 0 or m == 0:
        ts_def = 0.5 if P_scope is not None else None
        A0 = assign(P, 0.5, tau_min_floor, P_scope=P_scope, tau_scope=ts_def)
        return (0.0, 0.5, float(tau_min_floor), ts_def, evaluate(A0, P, Y, M, subs, key_papers))

    topics = sorted({s['topic'] for s in subs} | {l.split('/')[0] for p in key_papers for l in p['labels']})
    tid = {t: i for i, t in enumerate(topics)}
    n_topics = len(topics)
    T_mat = np.zeros((m, n_topics), dtype=np.int32)
    for j, s in enumerate(subs):
        T_mat[j, tid[s['topic']]] = 1

    Y_top = np.zeros((n, n_topics), dtype=bool)
    none_true = np.zeros(n, dtype=bool)
    for r, p in enumerate(key_papers):
        if not p['labels']:
            none_true[r] = True
        for l in p['labels']:
            Y_top[r, tid[l.split('/')[0]]] = True

    Y_pos = (Y == 1) & (M == 1)
    Y_neg = (Y == 0) & (M == 1)
    fn_off = Y_pos.sum(axis=1)
    tfn_off = Y_top.sum(axis=1)
    none_true_int = none_true.astype(np.int64)
    none_false_int = (~none_true).astype(np.int64)

    rows_idx = np.arange(n)
    best_j = P.argmax(axis=1)
    best_p = P[rows_idx, best_j]
    ps_arr = np.asarray(P_scope, dtype=np.float64) if P_scope is not None else None

    tau_grid = np.arange(0.16, 0.961, 0.02)
    tau_min_all = np.concatenate([np.arange(0.02, 0.10, 0.02), np.arange(0.10, 0.951, 0.05)])
    if ps_arr is not None:
        tau_scope_grid = np.arange(0.15, 0.851, 0.05) if none_true.any() else np.array([0.5])
    else:
        tau_scope_grid = [None]

    best_tuple: tuple[float, float, float, float | None] | None = None
    for tau in tau_grid:
        tm_grid = tau_min_all[(tau_min_all >= tau_min_floor - 1e-9) & (tau_min_all <= tau + 1e-9)]
        if len(tm_grid) == 0:
            continue
        A_on = P >= tau
        A_on[rows_idx, best_j] = True
        tp_on = (A_on & Y_pos).sum(axis=1)
        fp_on = (A_on & Y_neg).sum(axis=1)
        fn_on = ((~A_on) & Y_pos).sum(axis=1)

        A_top_on = (A_on.astype(np.int32) @ T_mat) > 0
        ttp_on = (A_top_on & Y_top).sum(axis=1)
        tfp_on = (A_top_on & ~Y_top).sum(axis=1)
        tfn_on = ((~A_top_on) & Y_top).sum(axis=1)

        for tau_min in tm_grid:
            ok_min = best_p >= tau_min
            for tau_scope in tau_scope_grid:
                ok = (ok_min & (ps_arr >= tau_scope)) if (ps_arr is not None and tau_scope is not None) else ok_min
                not_ok = ~ok
                tp = int(tp_on[ok].sum())
                fp = int(fp_on[ok].sum())
                fn = int(fn_on[ok].sum() + fn_off[not_ok].sum())
                ttp = int(ttp_on[ok].sum())
                tfp = int(tfp_on[ok].sum())
                tfn = int(tfn_on[ok].sum() + tfn_off[not_ok].sum())
                ntp = int(none_true_int[not_ok].sum())
                nfp = int(none_false_int[not_ok].sum())
                nfn = int(none_true_int[ok].sum())
                # Subtopic F1 matters most; topic F1 and getting out-of-scope papers right count too.
                score = _fast_f1(tp, fp, fn) + 0.5 * _fast_f1(ttp, tfp, tfn) + 0.1 * _fast_f1(ntp, nfp, nfn)
                if best_tuple is None or score > best_tuple[0] + 1e-12:
                    best_tuple = (score, float(tau), float(tau_min), None if tau_scope is None else float(tau_scope))

    if best_tuple is None:
        ts_def = 0.5 if P_scope is not None else None
        tau_fb = max(0.5, float(tau_min_floor))
        A_fb = assign(P, tau_fb, tau_min_floor, P_scope=P_scope, tau_scope=ts_def)
        return (0.0, tau_fb, float(tau_min_floor), ts_def, evaluate(A_fb, P, Y, M, subs, key_papers))

    score, tau_b, tm_b, ts_b = best_tuple
    ev = evaluate(assign(P, tau_b, tm_b, P_scope=P_scope, tau_scope=ts_b), P, Y, M, subs, key_papers)
    return (score, tau_b, tm_b, ts_b, ev)


def tune_thresholds(P, Y, M, subs, key_papers, tau_min_floor: float = TAU_MIN_FLOOR):
    """Single-stage threshold tuning returning ``(score, tau, tau_min, eval_dict)``."""
    score, tau, tau_min, _, ev = _search_thresholds(
        P, Y, M, subs, key_papers, tau_min_floor=tau_min_floor, P_scope=None,
    )
    return (score, tau, tau_min, ev)


def tune_two_stage_thresholds(P, P_scope, Y, M, subs, key_papers, tau_min_floor: float = TAU_MIN_FLOOR):
    """Joint two-stage threshold tuning returning ``(score, tau, tau_min, tau_scope, eval_dict)``."""
    score, tau, tau_min, tau_scope, ev = _search_thresholds(
        P, Y, M, subs, key_papers, tau_min_floor=tau_min_floor, P_scope=P_scope,
    )
    return (score, tau, tau_min, 0.5 if tau_scope is None else tau_scope, ev)


def detect_platforms(papers, rules, main_texts):
    """Multi-source rule hits (>= 2 of concepts, keywords, arXiv, text) plus taxonomy-driven fallback rules."""
    hits = probe_hits(papers, rules)
    out = defaultdict(dict)
    for k, v in hits.items():
        for i in v:
            out[i][k] = 'rules'
    compiled_fallbacks = []
    for plat_id, rule in (rules or {}).items():
        for fb in rule.get('fallback_rules') or ():
            inc = [re.compile(pat, re.I) for pat in (fb.get('include') or ()) if pat]
            exc = re.compile(fb['exclude'], re.I) if fb.get('exclude') else None
            label = str(fb.get('label') or 'fallback keywords')
            if inc:
                compiled_fallbacks.append((plat_id, label, inc, exc))
    for i, t in enumerate(main_texts):
        for plat_id, label, inc, exc in compiled_fallbacks:
            if all(rx.search(t) for rx in inc) and (exc is None or not exc.search(t)):
                out[i].setdefault(plat_id, label)
    return out


def build_scope_base_features(
    ood_mat: np.ndarray,
    papers: list[dict],
    plats: dict[int, dict[str, str]],
    core_topic_ids: tuple[str, ...] | set[str] | list[str] = (),
) -> np.ndarray:
    """Combine Stage-1 semantic OOD features with bibliographic & platform signals (positively oriented for in_scope)."""
    n = len(papers)
    ood_arr = np.asarray(ood_mat, dtype=np.float32)
    extra = np.zeros((n, len(SCOPE_EXTRA_FEATURES)), dtype=np.float32)
    if n == 0:
        return np.zeros((0, len(OOD_FEATURES) + len(SCOPE_EXTRA_FEATURES)), dtype=np.float32)
    core_set = {_oa_short_id(t) for t in (core_topic_ids or ()) if t}
    for i, p in enumerate(papers):
        if plats.get(i):
            extra[i, 0] = 1.0
        ax_prim = (p.get('arxiv_primary') or '').strip()
        ax_cats = p.get('arxiv') or ()
        if ax_prim == 'quant-ph' or 'quant-ph' in ax_cats:
            extra[i, 1] = 1.0
        topics = p.get('topics') or ()
        if topics and core_set:
            first_tid = _oa_short_id(topics[0].get('id')) if isinstance(topics[0], dict) else ''
            if first_tid in core_set:
                extra[i, 2] = 1.0
            core_scores = [
                float(t.get('score') or 0.0)
                for t in topics
                if isinstance(t, dict) and _oa_short_id(t.get('id')) in core_set
            ]
            if core_scores:
                extra[i, 3] = 1.0
                extra[i, 4] = float(np.clip(max(core_scores), 0.0, 1.0))
    return np.hstack([ood_arr, extra]).astype(np.float32)


def _loo_centroid_cos(E64: np.ndarray, idx: np.ndarray, S: np.ndarray) -> np.ndarray:
    """Exact O(1) leave-one-out cosine similarity for rows in ``idx`` against sum vector ``S``."""
    if len(idx) == 0:
        return np.zeros(0, dtype=np.float64)
    if len(idx) == 1:
        return np.zeros(1, dtype=np.float64)
    Ei = E64[idx]
    ei_norm2 = np.sum(Ei * Ei, axis=1)
    dot_i = Ei @ S
    norm_S2 = float(np.dot(S, S))
    num = dot_i - ei_norm2
    den = np.sqrt(np.maximum(norm_S2 - 2.0 * dot_i + ei_norm2, 0.0))
    return np.clip(np.where(den > 1e-9, num / np.maximum(den, 1e-9), 0.0), -1.0, 1.0)


def compute_ood_contrast(
    Ec_train: np.ndarray,
    y_train: np.ndarray,
    Ec_eval: np.ndarray,
    *,
    is_train_self: bool = False,
) -> tuple[np.ndarray, np.ndarray | None, np.ndarray | None]:
    """Leakage-free cosine margin ``cos(e, mu_pos) - cos(e, mu_neg)`` using exact O(1) LOO on training rows."""
    n_eval = len(Ec_eval)
    if (
        n_eval == 0
        or Ec_train.ndim != 2
        or Ec_eval.ndim != 2
        or Ec_train.shape[1] == 0
        or Ec_train.shape[1] != Ec_eval.shape[1]
    ):
        return np.zeros(n_eval, dtype=np.float32), None, None

    y_arr = np.asarray(y_train, dtype=np.float64) > 0.5
    pos_idx = np.where(y_arr)[0]
    neg_idx = np.where(~y_arr)[0]
    if len(pos_idx) == 0 or len(neg_idx) == 0:
        return np.zeros(n_eval, dtype=np.float32), None, None

    Etr64 = np.asarray(Ec_train, dtype=np.float64)
    Eev64 = np.asarray(Ec_eval, dtype=np.float64)
    S_pos = Etr64[pos_idx].sum(axis=0)
    S_neg = Etr64[neg_idx].sum(axis=0)
    n_pos = float(np.linalg.norm(S_pos))
    n_neg = float(np.linalg.norm(S_neg))
    if n_pos <= 1e-12 or n_neg <= 1e-12:
        return np.zeros(n_eval, dtype=np.float32), None, None

    mu_pos = S_pos / n_pos
    mu_neg = S_neg / n_neg
    sim_pos = Eev64 @ mu_pos
    sim_neg = Eev64 @ mu_neg
    if is_train_self and n_eval == len(Ec_train):
        sim_pos = sim_pos.copy()
        sim_neg = sim_neg.copy()
        sim_pos[pos_idx] = _loo_centroid_cos(Etr64, pos_idx, S_pos)
        sim_neg[neg_idx] = _loo_centroid_cos(Etr64, neg_idx, S_neg)
    contrast = np.clip(sim_pos - sim_neg, -2.0, 2.0).astype(np.float32)
    return contrast, mu_pos.astype(np.float32), mu_neg.astype(np.float32)


def fit_scope_model(
    scope_base_tr: np.ndarray,
    Ec_tr: np.ndarray,
    y_scope_tr: np.ndarray,
    *,
    l2: float = L2_OOD,
    monotone: bool = True,
) -> dict:
    """Fit the calibrated paper-level QIST serving scope gate with leakage-free LOO negative contrast."""
    base_arr = np.asarray(scope_base_tr, dtype=np.float64)
    y_arr = np.asarray(y_scope_tr, dtype=np.float64)
    contrast, mu_pos, mu_neg = compute_ood_contrast(Ec_tr, y_arr, Ec_tr, is_train_self=True)
    if len(base_arr):
        X = np.hstack([base_arr, contrast.astype(np.float64)[:, None]])
        scaler = Scaler().fit(X)
        Xs = scaler(X)
        nn_idx = list(range(1, 1 + X.shape[1])) if monotone else None
        w = fit_logistic(Xs, y_arr, w_sample=None, l2=l2, non_negative_idx=nn_idx)
    else:
        scaler = Scaler().fit(np.zeros((1, len(SCOPE_FEATURES)), dtype=np.float64))
        w = np.zeros(1 + len(SCOPE_FEATURES), dtype=np.float64)
    return {
        'w': w,
        'mu': scaler.mu,
        'sd': scaler.sd,
        'features': list(SCOPE_FEATURES),
        'mu_pos': mu_pos,
        'mu_neg': mu_neg,
        'l2': float(l2),
        'monotone': bool(monotone),
    }


def predict_scope_model(scope_model: dict, scope_base: np.ndarray, Ec: np.ndarray) -> np.ndarray:
    """Predict serving P(in_scope | paper) in [0, 1] using trained scope gate and prototype contrast."""
    base_arr = np.asarray(scope_base, dtype=np.float64)
    n = len(base_arr)
    if n == 0:
        return np.zeros(0, dtype=np.float64)
    mu_pos = scope_model.get('mu_pos')
    mu_neg = scope_model.get('mu_neg')
    if (
        mu_pos is not None
        and mu_neg is not None
        and Ec.ndim == 2
        and Ec.shape[1] == len(mu_pos)
    ):
        E64 = np.asarray(Ec, dtype=np.float64)
        contrast = np.clip(E64 @ np.asarray(mu_pos, dtype=np.float64) - E64 @ np.asarray(mu_neg, dtype=np.float64), -2.0, 2.0)
    else:
        contrast = np.zeros(n, dtype=np.float64)
    X = np.hstack([base_arr, contrast[:, None]])
    Xs = (X - scope_model['mu']) / scope_model['sd']
    return predict(scope_model['w'], Xs)


def _stratified_binary_folds(y: np.ndarray, n_folds: int = 5, seed: int = 7) -> np.ndarray:
    y_bin = (np.asarray(y) > 0.5).astype(np.int8)
    n = len(y_bin)
    k = max(1, min(int(n_folds), n))
    if k <= 1:
        return np.zeros(n, dtype=np.int64)
    rng = np.random.default_rng(seed)
    folds = np.zeros(n, dtype=np.int64)
    for cls in (0, 1):
        idx = rng.permutation(np.where(y_bin == cls)[0])
        for pos, i in enumerate(idx):
            folds[i] = pos % k
    return folds


def oof_scope_predictions(
    scope_base: np.ndarray,
    Ec: np.ndarray,
    y_scope: np.ndarray,
    *,
    n_folds: int = 5,
    seed: int = 7,
    l2: float = L2_OOD,
    monotone: bool = True,
) -> np.ndarray:
    """Leakage-free stratified out-of-fold P(in_scope | paper) predictions (prototypes fit inside each fold)."""
    n = len(scope_base)
    if n == 0:
        return np.zeros(0, dtype=np.float64)
    if n < 2:
        mod = fit_scope_model(scope_base, Ec, y_scope, l2=l2, monotone=monotone)
        return predict_scope_model(mod, scope_base, Ec)
    k = min(int(n_folds), n)
    folds = _stratified_binary_folds(y_scope, n_folds=k, seed=seed)
    P_oof = np.zeros(n, dtype=np.float64)
    for f in range(k):
        tr = folds != f
        te = folds == f
        if not tr.any() or not te.any():
            continue
        mod = fit_scope_model(scope_base[tr], Ec[tr], y_scope[tr], l2=l2, monotone=monotone)
        P_oof[te] = predict_scope_model(mod, scope_base[te], Ec[te])
    return P_oof


def evaluate_scope(
    P_scope: np.ndarray,
    y_scope: np.ndarray,
    tau_scope: float,
    eval_mask: np.ndarray | None = None,
) -> dict:
    """Evaluate binary in-scope / out-of-scope predictions and probability calibration."""
    p_all = np.asarray(P_scope, dtype=np.float64)
    y_all = (np.asarray(y_scope, dtype=np.float64) > 0.5)
    if eval_mask is not None:
        mask = np.asarray(eval_mask, dtype=bool)
        p = p_all[mask]
        y = y_all[mask]
    else:
        p = p_all
        y = y_all
    n = len(y)
    if n == 0:
        return {
            'n_eval': 0, 'n_in_scope': 0, 'n_out_of_scope': 0,
            'n_pred_in': 0, 'n_pred_out': 0,
            'qist_prf': (0.0, 0.0, 0.0), 'ood_prf': (0.0, 0.0, 0.0),
            'brier': 0.0, 'ece': 0.0,
        }
    pred_in = p >= float(tau_scope)
    tp_in = int((pred_in & y).sum())
    fp_in = int((pred_in & ~y).sum())
    fn_in = int((~pred_in & y).sum())
    tp_ood = int((~pred_in & ~y).sum())
    cal = calibration_metrics(p[:, None], y.astype(np.float64)[:, None], np.ones((n, 1), dtype=np.float64))
    return {
        'n_eval': n,
        'n_in_scope': int(y.sum()),
        'n_out_of_scope': int((~y).sum()),
        'n_pred_in': int(pred_in.sum()),
        'n_pred_out': int((~pred_in).sum()),
        'qist_prf': prf(tp_in, fp_in, fn_in),
        'ood_prf': prf(tp_ood, fn_in, fp_in),
        'brier': cal['brier'],
        'ece': cal['ece'],
    }


def tune_scope_threshold(
    P_scope: np.ndarray,
    y_scope: np.ndarray,
    eval_mask: np.ndarray | None = None,
    *,
    min_qist_recall: float = DEFAULT_MIN_SCOPE_RECALL,
) -> tuple[float, dict]:
    """Select tau_serve_scope maximizing OOD F1 subject to true-QIST recall >= min_qist_recall."""
    p_all = np.asarray(P_scope, dtype=np.float64)
    y_all = (np.asarray(y_scope, dtype=np.float64) > 0.5)
    mask = np.asarray(eval_mask, dtype=bool) if eval_mask is not None else np.ones(len(y_all), dtype=bool)
    # Fall back to full slice if eval_mask lacks both classes (e.g. a dedicated-only custom scope).
    if len(y_all) and (not (y_all[mask].any() and (~y_all[mask]).any())):
        mask = np.ones(len(y_all), dtype=bool)
    p = p_all[mask]
    y = y_all[mask]
    n_pos = int(y.sum())
    n_neg = int((~y).sum())
    if n_pos < 1 or n_neg < 2:
        ev = evaluate_scope(p_all, y_all, 0.0, eval_mask=mask)
        ev['min_qist_recall'] = float(min_qist_recall)
        ev['threshold_met'] = False
        ev['fallback_reason'] = 'insufficient_negatives' if n_neg < 2 else 'insufficient_positives'
        return 0.0, ev

    grid = np.arange(0.05, 0.951, 0.01)
    feasible: list[tuple[tuple[float, float, float], float]] = []
    best_recall_fallback: tuple[float, float] = (-1.0, 0.0)
    for t in grid:
        pred_in = p >= t
        tp_in = int((pred_in & y).sum())
        fp_in = int((pred_in & ~y).sum())
        fn_in = int((~pred_in & y).sum())
        tp_ood = int((~pred_in & ~y).sum())
        qist_r = tp_in / n_pos
        ood_p, _, ood_f1 = prf(tp_ood, fn_in, fp_in)
        if qist_r > best_recall_fallback[0] + 1e-12:
            best_recall_fallback = (qist_r, float(t))
        if qist_r >= float(min_qist_recall) - 1e-12:
            feasible.append(((round(ood_f1, 12), round(ood_p, 12), round(qist_r, 12)), float(t)))

    if feasible:
        best_key = max(k for k, _ in feasible)
        tied_ts = [t for k, t in feasible if k == best_key]
        tau = round(float(np.median(tied_ts)), 4)
        met = True
    else:
        tau = 0.0 if best_recall_fallback[0] < float(min_qist_recall) else round(best_recall_fallback[1], 4)
        met = False

    ev = evaluate_scope(p_all, y_all, tau, eval_mask=mask)
    ev['min_qist_recall'] = float(min_qist_recall)
    ev['threshold_met'] = met
    return tau, ev
