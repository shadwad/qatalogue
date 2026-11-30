#!/usr/bin/env python3
"""Build the search tables in serve.db.tmp: the name search of researchers and institutions, and the paper search.

Writes:
  authors_fts        trigram FTS5 over served researchers' names, ORCIDs and search aliases (placeholders left out)
  institutions_fts   trigram FTS5 over served institutions' names, ROR ids, location codes and search aliases
  paper_index        row -> paper_id, plus the paper's vector (int8, one scale per vector)
                     after corpus mean-centering and deterministic block-128 orthogonal FWHT
                     rotation Q = H_blk D_2 P H_blk D_1 (preserving exact inner products while
                     eliminating outlier-channel quantization distortion).
  paper_search       FTS5 over title / abstract / keywords / curated taxonomy subtopics (stored in
                     column 4 `concepts` for schema stability), contentless (abstract text is
                     indexed for matching but never stored in, or served from, the serve DB).
  paper_index_meta   model settings + transform metadata (`vec_transform`, `vec_mean`, FWHT seed/block);
                     the server refuses a model/dim mismatch.

Target: serve.db.tmp (run before finalize_build.py).
Reads main.authors / main.institutions / main.paper_topics, staging.paper_text_effective and
staging.paper_embeddings_effective (a kept paper with what its set-aside copies add), and data/taxonomy.json.
"""
from __future__ import annotations

import base64
import json
import os
import re
from collections import defaultdict
from pathlib import Path

import numpy as np

from pipeline.core import embedding
from pipeline.core.logger import setup_pipeline_logger
from pipeline.core.text import (
    best_abstract,
    clean_abstract as _clean_abstract,
    clean_title,
    strip_html,
)
from pipeline.db.connection import STAGING_DB_PATH, open_build, serve_tmp_path

# Kept as module aliases for callers/tests referencing build_search_index.strip / clean_abstract.
strip = strip_html
clean_abstract = _clean_abstract

logger = setup_pipeline_logger("build_search", "build_search.log")

TAXONOMY_PATH = Path(__file__).resolve().parents[2] / "data" / "taxonomy.json"
VEC_TRANSFORM_NAME = "center_fwht128_v1"
VEC_FWHT_SEED = 20260401
VEC_FWHT_BLOCK = 128
UNIT_NORM_TOL = 5e-2


def concept_name(name: str) -> str:
    """Strip parenthetical disambiguators from concept/topic labels."""
    return re.sub(r"\s*\([^)]*\)", "", name or "").strip()


def _splitmix32_next(state: int) -> tuple[int, int]:
    """Deterministic 32-bit unsigned SplitMix32 step (bit-identical in Python and JS Math.imul)."""
    state = (state + 0x9E3779B9) & 0xFFFFFFFF
    z = state
    z = ((z ^ (z >> 16)) * 0x85EBCA6B) & 0xFFFFFFFF
    z = ((z ^ (z >> 13)) * 0xC2B2AE35) & 0xFFFFFFFF
    z = (z ^ (z >> 16)) & 0xFFFFFFFF
    return state, z


def fwht_params(dim: int, *, seed: int = VEC_FWHT_SEED) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Deterministic orthogonal rotation parameters (D_1, P, D_2) for Q = H_blk D_2 P H_blk D_1."""
    state = seed & 0xFFFFFFFF
    d1 = np.empty(dim, dtype=np.float32)
    for i in range(dim):
        state, r = _splitmix32_next(state)
        d1[i] = 1.0 if (r & 1) == 0 else -1.0

    perm = np.arange(dim, dtype=np.int64)
    for i in range(dim - 1, 0, -1):
        state, r = _splitmix32_next(state)
        j = r % (i + 1)
        perm[i], perm[j] = perm[j], perm[i]

    d2 = np.empty(dim, dtype=np.float32)
    for i in range(dim):
        state, r = _splitmix32_next(state)
        d2[i] = 1.0 if (r & 1) == 0 else -1.0

    return d1, perm, d2


def fwht_block(x: np.ndarray, *, block: int = VEC_FWHT_BLOCK) -> np.ndarray:
    """Normalized block-wise Fast Walsh-Hadamard Transform (orthogonal, symmetric, involutory)."""
    arr = np.asarray(x, dtype=np.float32)
    orig_1d = arr.ndim == 1
    if orig_1d:
        arr = arr[None, :]
    n, d = arr.shape
    if block <= 0 or (block & (block - 1)) != 0 or d % block != 0:
        raise ValueError(f"dim={d} must be a multiple of power-of-two block={block}")
    y = arr.reshape(n, d // block, block).copy()
    h = 1
    while h < block:
        y = y.reshape(n, d // block, block // (2 * h), 2, h)
        a = y[..., 0, :].copy()
        b = y[..., 1, :].copy()
        y[..., 0, :] = a + b
        y[..., 1, :] = a - b
        y = y.reshape(n, d // block, block)
        h <<= 1
    y *= np.float32(1.0 / np.sqrt(block))
    out = y.reshape(n, d)
    return out[0] if orig_1d else out


def orthogonal_rotate(
    x: np.ndarray,
    *,
    seed: int = VEC_FWHT_SEED,
    block: int = VEC_FWHT_BLOCK,
) -> np.ndarray:
    """Apply deterministic orthogonal matrix Q = H_blk D_2 P H_blk D_1 in O(n * d log block)."""
    arr = np.asarray(x, dtype=np.float32)
    orig_1d = arr.ndim == 1
    if orig_1d:
        arr = arr[None, :]
    d = arr.shape[1]
    d1, perm, d2 = fwht_params(d, seed=seed)
    y = arr * d1
    y = fwht_block(y, block=block)
    y = y[:, perm]
    y = y * d2
    y = fwht_block(y, block=block)
    return y[0] if orig_1d else y


def quantize(blob: bytes, dim: int) -> tuple[bytes, float]:
    """Quantize a single little-endian float32 vector blob to int8 with finite-value validation."""
    if len(blob) != dim * 4:
        raise ValueError(f"Expected {dim * 4} bytes for dim={dim}, got {len(blob)}")
    v = np.frombuffer(blob, dtype="<f4", count=dim)
    if not np.all(np.isfinite(v)):
        raise ValueError("Non-finite value (NaN/Inf) in embedding vector")
    scale = float(np.max(np.abs(v))) / 127.0
    if scale == 0.0:
        return bytes(dim), 1.0
    q = np.clip(np.rint(v / scale), -127, 127).astype("<i1")
    return q.tobytes(), scale


def quantize_matrix(vecs: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Vectorized per-row symmetric int8 quantization over float32 matrix `(n, dim)`."""
    arr = np.asarray(vecs, dtype=np.float32)
    if arr.ndim != 2:
        raise ValueError(f"Expected 2D matrix, got shape {arr.shape}")
    if arr.size == 0:
        return np.empty(arr.shape, dtype=np.int8), np.empty((arr.shape[0],), dtype=np.float32)
    if not np.all(np.isfinite(arr)):
        raise ValueError("Non-finite value (NaN/Inf) in embedding matrix")
    max_abs = np.max(np.abs(arr), axis=1)
    scales = max_abs / np.float32(127.0)
    scales = np.where(scales > 0.0, scales, np.float32(1.0)).astype(np.float32)
    q = np.clip(np.rint(arr / scales[:, None]), -127, 127).astype(np.int8)
    return q, scales


def encode_corpus_vectors(
    vecs: np.ndarray,
    *,
    seed: int = VEC_FWHT_SEED,
    block: int = VEC_FWHT_BLOCK,
    check_unit_norm: bool = True,
) -> tuple[np.ndarray, np.ndarray, np.ndarray, dict[str, str]]:
    """Center corpus embeddings, apply deterministic orthogonal FWHT rotation Q, and quantize to int8.

    For unit query q and unit doc e_i, exact inner product is reconstructed via:
      q . e_i = q . mu + <Q q, Q (e_i - mu)>
    """
    arr = np.asarray(vecs, dtype=np.float32)
    if arr.ndim != 2:
        raise ValueError(f"Expected 2D embedding array, got shape {arr.shape}")
    n, dim = arr.shape
    if n == 0:
        return (
            np.empty((0, dim), dtype=np.int8),
            np.empty((0,), dtype=np.float32),
            np.zeros((dim,), dtype=np.float32),
            {"vec_transform": "none"},
        )
    if not np.all(np.isfinite(arr)):
        raise ValueError("Non-finite value (NaN/Inf) in corpus embeddings")
    if check_unit_norm:
        norms = np.linalg.norm(arr.astype(np.float64), axis=1)
        min_norm, max_norm = float(norms.min()), float(norms.max())
        if abs(min_norm - 1.0) > UNIT_NORM_TOL or abs(max_norm - 1.0) > UNIT_NORM_TOL:
            raise ValueError(
                f"Expected unit-normalized embeddings (|norm - 1| <= {UNIT_NORM_TOL}); "
                f"got min={min_norm:.4f}, max={max_norm:.4f}"
            )

    mu = arr.mean(axis=0, dtype=np.float64).astype(np.float32)
    if dim % block == 0:
        centered = arr - mu
        rotated = orthogonal_rotate(centered, seed=seed, block=block)
        q_mat, scales = quantize_matrix(rotated)
        meta = {
            "vec_transform": VEC_TRANSFORM_NAME,
            "vec_fwht_seed": str(seed),
            "vec_fwht_block": str(block),
            "vec_mean": base64.b64encode(mu.astype("<f4").tobytes()).decode("ascii"),
            "vec_mean_norm": f"{float(np.linalg.norm(mu)):.6f}",
        }
        return q_mat, scales, mu, meta

    q_mat, scales = quantize_matrix(arr)
    return q_mat, scales, mu, {"vec_transform": "none"}


def load_taxonomy_terms(path: Path | None = None) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
    """Load curated topic names and subtopic (name + definition + search_terms) from data/taxonomy.json."""
    target = path or TAXONOMY_PATH
    if not target.exists():
        return {}, {}
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as err:
        logger.warning(f"Could not read taxonomy {target}: {err}")
        return {}, {}

    topic_terms: dict[str, list[str]] = {}
    subtopic_terms: dict[str, list[str]] = {}
    for topic in raw.get("topics") or []:
        tid = topic.get("id")
        if not tid:
            continue
        t_parts = [topic.get("name") or ""]
        topic_terms[tid] = [p.strip() for p in t_parts if isinstance(p, str) and p.strip()]
        for sub in topic.get("subtopics") or []:
            sid = sub.get("id")
            if not sid:
                continue
            parts: list[str] = []
            for field in (sub.get("name"), sub.get("definition")):
                if isinstance(field, str) and field.strip():
                    parts.append(field.strip())
            for term in sub.get("search_terms") or []:
                if isinstance(term, str) and term.strip():
                    parts.append(term.strip())
            subtopic_terms[f"{tid}/{sid}"] = parts
    return topic_terms, subtopic_terms


def format_curated_topics(
    topic_ids: list[str],
    topic_terms: dict[str, list[str]],
    subtopic_terms: dict[str, list[str]],
) -> str:
    """Format a paper's curated subtopic names/definitions (and topic names) for FTS5 indexing."""
    if not topic_ids:
        return ""
    seen: set[str] = set()
    parts: list[str] = []

    def _add(text: str) -> None:
        cleaned = concept_name(text)
        key = cleaned.lower()
        if cleaned and key not in seen:
            seen.add(key)
            parts.append(cleaned)

    subtopics = sorted(t for t in topic_ids if "/" in t)
    topics = sorted(t for t in topic_ids if "/" not in t)
    for st in subtopics:
        terms = subtopic_terms.get(st)
        if terms:
            for item in terms:
                _add(item)
        else:
            _add(st.rsplit("/", 1)[-1].replace("-", " ").replace("_", " "))
    for tp in topics:
        terms = topic_terms.get(tp)
        if terms:
            for item in terms:
                _add(item)
        elif not subtopics:
            _add(tp.replace("-", " ").replace("_", " "))
    return " ; ".join(parts)


def build_name_search(conn) -> None:
    """authors_fts and institutions_fts: what the list search matches names against."""
    conn.executescript("""
        DROP TABLE IF EXISTS authors_fts;
        DROP TABLE IF EXISTS institutions_fts;
        CREATE VIRTUAL TABLE authors_fts USING fts5(
          author_id UNINDEXED, name, orcid, aliases,
          tokenize='trigram remove_diacritics 1'
        );
        CREATE VIRTUAL TABLE institutions_fts USING fts5(
          inst_id UNINDEXED, display_name, ror, location_code, aliases,
          tokenize='trigram remove_diacritics 1'
        );
    """)
    conn.execute("""INSERT INTO authors_fts (author_id, name, orcid, aliases)
                    SELECT author_id, name, orcid, search_aliases FROM main.authors
                    WHERE is_placeholder = 0 AND name IS NOT NULL ORDER BY author_id""")
    conn.execute("""INSERT INTO institutions_fts (inst_id, display_name, ror, location_code, aliases)
                    SELECT inst_id, display_name, ror, location_code, search_aliases FROM main.institutions
                    ORDER BY inst_id""")
    conn.executescript("""
        INSERT INTO authors_fts(authors_fts) VALUES ('optimize');
        INSERT INTO institutions_fts(institutions_fts) VALUES ('optimize');
    """)


def main() -> None:
    cfg = embedding.load_config()
    model = embedding.model_id(cfg)
    dim = cfg["dim"]
    topic_terms, subtopic_terms = load_taxonomy_terms()
    logger.info(f"Writing the search tables into {serve_tmp_path()}")
    with open_build() as conn:
        logger.info("Building the name search...")
        build_name_search(conn)
        conn.commit()
        conn.execute("ATTACH DATABASE ? AS staging", (os.path.abspath(STAGING_DB_PATH),))
        rows = conn.execute("""
            SELECT f.paper_id, f.title, t.abstract_openalex, t.arxiv_abstract, t.abstract_crossref, t.abstract_fallback,
                   t.keywords, e.vec, e.dim, e.model
            FROM main.paper_facts f
            LEFT JOIN staging.paper_text_effective t ON t.paper_id = f.paper_id
            LEFT JOIN staging.paper_embeddings_effective e ON e.paper_id = f.paper_id
            ORDER BY f.paper_id""").fetchall()

        paper_topics_map: dict[str, list[str]] = defaultdict(list)
        for pid, tid in conn.execute("SELECT paper_id, topic_id FROM main.paper_topics ORDER BY paper_id, topic_id"):
            paper_topics_map[pid].append(tid)

        # Gather valid raw embeddings and run vectorized centering + orthogonal FWHT quantization once.
        valid_positions: list[int] = []
        raw_vecs: list[np.ndarray] = []
        no_vec = wrong_model = 0
        expected_bytes = dim * 4
        for idx, row_data in enumerate(rows):
            vec, vdim, vec_model = row_data[7], row_data[8], row_data[9]
            if vec is None:
                no_vec += 1
            elif vec_model != model or vdim != dim or len(vec) != expected_bytes:
                wrong_model += 1
            else:
                valid_positions.append(idx)
                raw_vecs.append(np.frombuffer(vec, dtype="<f4", count=dim))

        vec_by_pos: dict[int, tuple[bytes, float]] = {}
        transform_meta: dict[str, str] = {"vec_transform": "none"}
        if raw_vecs:
            mat = np.vstack(raw_vecs).astype(np.float32, copy=False)
            q_mat, scales, _mu, transform_meta = encode_corpus_vectors(mat)
            for k, pos in enumerate(valid_positions):
                vec_by_pos[pos] = (q_mat[k].tobytes(), float(scales[k]))

        conn.execute("DROP TABLE IF EXISTS paper_search")
        conn.execute("DROP TABLE IF EXISTS paper_index")
        conn.execute("DROP TABLE IF EXISTS paper_index_meta")
        conn.execute("CREATE VIRTUAL TABLE paper_search USING fts5(title, abstract, keywords, concepts, content='', tokenize='porter unicode61')")
        conn.execute("""
            CREATE TABLE paper_index (
                row INTEGER PRIMARY KEY,      -- = paper_search rowid
                paper_id TEXT NOT NULL UNIQUE,
                vec BLOB,                     -- int8[dim]; NULL if the paper has no vector
                vec_scale REAL
            )
        """)
        conn.execute("CREATE TABLE paper_index_meta (key TEXT PRIMARY KEY, value TEXT)")

        no_text = 0
        search_batch, index_batch = [], []
        for pos, (pid, title, ab_oa, ab_ax, ab_cr, ab_fb, kw, _vec, _vdim, _vec_model) in enumerate(rows):
            row = pos + 1
            abstract = best_abstract(ab_oa, ab_ax, ab_cr, ab_fb)
            keywords = " ; ".join(k[0] for k in json.loads(kw or "[]") if k and k[0])
            curated_topics = format_curated_topics(paper_topics_map.get(pid, []), topic_terms, subtopic_terms)
            no_text += not abstract
            search_batch.append((row, clean_title(title), abstract, keywords, curated_topics))
            q_entry = vec_by_pos.get(pos)
            q, scale = q_entry if q_entry is not None else (None, None)
            index_batch.append((row, pid, q, scale))
            if len(search_batch) >= 2000:
                conn.executemany("INSERT INTO paper_search (rowid, title, abstract, keywords, concepts) VALUES (?, ?, ?, ?, ?)", search_batch)
                conn.executemany("INSERT INTO paper_index (row, paper_id, vec, vec_scale) VALUES (?, ?, ?, ?)", index_batch)
                search_batch.clear()
                index_batch.clear()
        if search_batch:
            conn.executemany("INSERT INTO paper_search (rowid, title, abstract, keywords, concepts) VALUES (?, ?, ?, ?, ?)", search_batch)
            conn.executemany("INSERT INTO paper_index (row, paper_id, vec, vec_scale) VALUES (?, ?, ?, ?)", index_batch)

        meta = {
            "model": model, "dtype": cfg["dtype"], "pooling": cfg["pooling"], "dim": str(dim),
            "papers": str(len(rows)), "with_vectors": str(len(valid_positions)),
            **transform_meta,
        }
        conn.executemany("INSERT INTO paper_index_meta VALUES (?, ?)", meta.items())
        conn.execute("INSERT INTO paper_search(paper_search) VALUES ('optimize')")

    logger.info(
        f"Indexed {len(rows)} papers ({no_text} without abstract); vectors for {meta['with_vectors']} "
        f"(transform={transform_meta.get('vec_transform', 'none')})"
    )
    if no_vec or wrong_model:
        logger.warning(f"{no_vec} papers have no vector and {wrong_model} were made with another model: "
                       f"run `make embed` and rebuild for full meaning-based search")


if __name__ == "__main__":
    main()
