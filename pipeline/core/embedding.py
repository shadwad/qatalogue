"""
Embedding configuration loader and shared geometric post-processing utilities.

Loads `pipeline/config/embedding.json` (shared between pipeline indexing and server query embedding)
and implements corpus-level All-but-the-Top centering / top-d0 PC removal (Mu & Viswanath 2018) plus
exact Cross-Domain Similarity Local Scaling (CSLS; Conneau et al. 2018) so topic discovery, topic
assignment, entity resolution, and search all share one isotropic embedding geometry while leaving
raw unit vectors in `staging.paper_embeddings` untouched.
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path

import numpy as np

CONFIG_PATH = Path(__file__).resolve().parents[1] / "config" / "embedding.json"
DEFAULT_GEOMETRY_PATH = Path(__file__).resolve().parents[2] / "data" / "topics" / "embedding_geometry.json"
_COMMIT = re.compile(r"^[0-9a-f]{40}$")
DEFAULT_D0 = 1
DEFAULT_CSLS_K = 10


def load_config(path: Path = CONFIG_PATH) -> dict:
    cfg = json.loads(Path(path).read_text(encoding="utf-8"))
    if not _COMMIT.match(str(cfg.get("revision", ""))):
        raise ValueError(f"{path}: revision must be a full 40-character commit hash of the model repository, "
                         f"got {cfg.get('revision')!r}")
    return cfg


def model_id(cfg: dict) -> str:
    return f"{cfg['model']}@{cfg['revision']}"


def l2_normalize(E: np.ndarray) -> np.ndarray:
    """Return a float32 copy of ``E`` with unit L2 row norms (zero rows stay finite zeros)."""
    arr = np.asarray(E, dtype=np.float32)
    if arr.size == 0:
        return arr.copy()
    if arr.ndim == 1:
        nrm = float(np.linalg.norm(arr))
        return (arr / nrm).astype(np.float32) if nrm > 1e-12 else np.zeros_like(arr, dtype=np.float32)
    norms = np.linalg.norm(arr, axis=1, keepdims=True)
    out = np.zeros_like(arr, dtype=np.float32)
    good = norms[:, 0] > 1e-12
    out[good] = arr[good] / norms[good]
    return out


def fit_geometry(
    E: np.ndarray,
    *,
    d0: int = DEFAULT_D0,
    model: str | None = None,
) -> dict:
    """Fit All-but-the-Top centering mean and top-``d0`` principal directions on corpus embeddings ``E``."""
    arr = np.asarray(E, dtype=np.float64)
    if arr.ndim != 2 or arr.shape[0] == 0 or arr.shape[1] == 0:
        return {
            "model": model or "",
            "dim": int(arr.shape[1]) if arr.ndim == 2 else 0,
            "n_papers": 0,
            "d0": 0,
            "mean": [],
            "components": [],
        }
    n, dim = arr.shape
    mu = arr.mean(axis=0)
    X = arr - mu
    k = max(0, min(int(d0), dim - 1, n - 1))
    comps: list[list[float]] = []
    if k > 0 and float(np.linalg.norm(X)) > 1e-9:
        cov = (X.T @ X) / max(n, 1)
        eigvals, eigvecs = np.linalg.eigh(cov)
        top_idx = np.argsort(eigvals)[::-1][:k]
        for idx in top_idx:
            if eigvals[idx] <= 1e-12:
                continue
            v = eigvecs[:, idx].astype(np.float64)
            # Canonicalize sign deterministically (largest-magnitude entry positive).
            anchor = int(np.argmax(np.abs(v)))
            if v[anchor] < 0:
                v = -v
            v /= np.linalg.norm(v) + 1e-12
            comps.append(v.astype(np.float32).tolist())
    return {
        "model": model or "",
        "dim": int(dim),
        "n_papers": int(n),
        "d0": len(comps),
        "mean": mu.astype(np.float32).tolist(),
        "components": comps,
    }


def transform_embeddings(
    E: np.ndarray,
    geometry: dict | None,
    *,
    normalize: bool = True,
) -> np.ndarray:
    """Apply corpus mean centering and top-``d0`` PC removal, preserving finite unit norms."""
    arr = np.asarray(E, dtype=np.float32)
    if arr.size == 0 or not geometry or not geometry.get("mean"):
        return l2_normalize(arr) if normalize else arr.astype(np.float32, copy=True)

    was_1d = arr.ndim == 1
    X = arr[None, :] if was_1d else arr
    mu = np.asarray(geometry["mean"], dtype=np.float32)
    if mu.shape[0] != X.shape[1]:
        raise ValueError(f"Geometry dim {mu.shape[0]} does not match embedding dim {X.shape[1]}")

    out = X - mu[None, :]
    comps_raw = geometry.get("components") or []
    if comps_raw:
        U = np.asarray(comps_raw, dtype=np.float32)  # (d0, dim)
        out = out - (out @ U.T) @ U

    if normalize:
        norms = np.linalg.norm(out, axis=1, keepdims=True)
        # If centering/projection collapses a degenerate identical vector to zero, fall back to original unit vector.
        collapsed = norms[:, 0] <= 1e-9
        if np.any(collapsed):
            orig = l2_normalize(X[collapsed])
            out = out.copy()
            out[collapsed] = orig
            norms = np.linalg.norm(out, axis=1, keepdims=True)
        out = np.divide(out, np.maximum(norms, 1e-12), dtype=np.float32)
    else:
        out = out.astype(np.float32, copy=False)
    return out[0] if was_1d else out


def save_geometry(path: Path, geometry: dict) -> None:
    """Atomically write ``embedding_geometry.json``."""
    out_path = Path(path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = out_path.with_name(f"{out_path.name}.{os.getpid()}.tmp")
    try:
        tmp.write_text(json.dumps(geometry, separators=(",", ":")) + "\n", encoding="utf-8")
        os.replace(tmp, out_path)
    except BaseException:
        if tmp.exists():
            tmp.unlink()
        raise


def load_geometry(path: Path = DEFAULT_GEOMETRY_PATH) -> dict | None:
    """Load persisted embedding geometry JSON if present."""
    p = Path(path)
    if not p.exists():
        return None
    return json.loads(p.read_text(encoding="utf-8"))


def isotropy_stats(E: np.ndarray, *, sample_size: int = 2000, seed: int = 42) -> dict[str, float]:
    """Measure mean and std of off-diagonal pairwise cosine similarity on a deterministic sample."""
    arr = l2_normalize(E)
    n = len(arr)
    if n < 2:
        return {"mean_cos": 0.0, "std_cos": 0.0}
    rng = np.random.default_rng(seed)
    idx = rng.choice(n, size=min(n, sample_size), replace=False) if n > sample_size else np.arange(n)
    X = arr[idx]
    S = X @ X.T
    tri = S[np.triu_indices(len(idx), k=1)]
    return {"mean_cos": float(tri.mean()), "std_cos": float(tri.std())}


def csls_knn(
    E: np.ndarray,
    k: int,
    *,
    k_csls: int = DEFAULT_CSLS_K,
    block: int = 1024,
) -> tuple[np.ndarray, np.ndarray]:
    """Exact global top-``k`` nearest neighbours ranked by Cross-Domain Similarity Local Scaling (CSLS).

    Returns ``(indices, csls_scores)`` of shape ``(n, min(k, max(0, n - 1)))``.
    """
    arr = l2_normalize(E)
    n = len(arr)
    k_eff = min(int(k), max(0, n - 1))
    if n == 0 or k_eff == 0:
        return np.zeros((n, 0), np.int32), np.zeros((n, 0), np.float32)

    kc = min(max(1, int(k_csls)), n - 1)
    # Pass 1: mean top-k_csls cosine similarity r_k(i) per paper (hubness baseline).
    rk = np.empty(n, dtype=np.float32)
    for s in range(0, n, block):
        S = arr[s:s + block] @ arr.T
        r = np.arange(S.shape[0])
        S[r, s + r] = -2.0
        top_k = np.partition(S, n - kc, axis=1)[:, -kc:]
        rk[s:s + block] = top_k.mean(axis=1)

    # Pass 2: exact CSLS(i, j) = 2*cos(i, j) - r_k(i) - r_k(j).
    idx = np.empty((n, k_eff), np.int32)
    sim = np.empty((n, k_eff), np.float32)
    for s in range(0, n, block):
        S = arr[s:s + block] @ arr.T
        C = (2.0 * S) - rk[s:s + block, None] - rk[None, :]
        r = np.arange(C.shape[0])
        C[r, s + r] = -1e9
        part = np.argpartition(-C, k_eff, axis=1)[:, :k_eff]
        ps = np.take_along_axis(C, part, 1)
        order = np.argsort(-ps, axis=1)
        idx[s:s + block] = np.take_along_axis(part, order, 1)
        sim[s:s + block] = np.take_along_axis(ps, order, 1)
    return idx, sim
