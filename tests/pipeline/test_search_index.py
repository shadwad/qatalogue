import base64
import json
import os
import sqlite3
import struct
import subprocess
import sys
import unittest

import numpy as np

import _env

SCRATCH = _env.init()
from pipeline.core import embedding, text as text_utils
from pipeline.db.connection import SERVE_TMP_PATH, get_staging_connection
from pipeline.scripts import build_search_index


def other_served_tables(serve_conn):
    """The served tables build_search_index.py reads besides paper_facts, empty unless a test filled them."""
    serve_conn.executescript("""
        CREATE TABLE IF NOT EXISTS authors (author_id TEXT PRIMARY KEY, name TEXT, orcid TEXT,
                                            is_placeholder INTEGER NOT NULL DEFAULT 0, search_aliases TEXT);
        CREATE TABLE IF NOT EXISTS institutions (inst_id TEXT PRIMARY KEY, display_name TEXT, ror TEXT,
                                                 location_code TEXT, search_aliases TEXT);
        CREATE TABLE IF NOT EXISTS paper_topics (paper_id TEXT NOT NULL, topic_id TEXT NOT NULL,
                                                 PRIMARY KEY (paper_id, topic_id));
    """)


class SearchIndexHelpers(unittest.TestCase):
    def test_strip_unescapes_html_entities_before_removing_tags(self):
        self.assertEqual(build_search_index.strip("H&lt;sub&gt;2&lt;/sub&gt;O &amp; <i>spin</i>"), "H 2 O & spin")
        self.assertEqual(build_search_index.strip("A&amp;lt;sup&amp;gt;2&amp;lt;/sup&amp;gt;   B"), "A 2 B")
        self.assertEqual(build_search_index.strip(None), "")

    def test_clean_abstract_strips_publisher_boilerplate_and_physh_tails(self):
        raw_aps = (
            "We demonstrate a logical qubit. "
            "Received 6 December 2017DOI:https://doi.org/10.1103/PhysRevA.96.000001©2017 American Physical Society"
            "Physics Subject Headings (PhySH)Research AreasQuantum computation"
        )
        self.assertEqual(build_search_index.clean_abstract(raw_aps), "We demonstrate a logical qubit.")
        raw_cc = (
            "Entanglement rates improve twofold. Published by the American Physical Society under the terms of the "
            "Creative Commons Attribution 4.0 International license. Further distribution of this work must maintain attribution."
        )
        self.assertEqual(build_search_index.clean_abstract(raw_cc), "Entanglement rates improve twofold.")
        normal = "We analyze copyright-free quantum benchmarks under realistic noise."
        self.assertEqual(build_search_index.clean_abstract(normal), normal)

    def test_quantize_round_trip_and_zero_vector(self):
        dim = 4
        vec = [0.5, -1.0, 0.25, 0.0]
        blob = struct.pack(f"<{dim}f", *vec)
        qbytes, scale = build_search_index.quantize(blob, dim)
        self.assertGreater(scale, 0.0)
        unpacked = struct.unpack(f"<{dim}b", qbytes)
        for original, q in zip(vec, unpacked):
            self.assertAlmostEqual(q * scale, original, delta=scale / 2 + 1e-6)

        zeros = struct.pack(f"<{dim}f", 0.0, 0.0, 0.0, 0.0)
        zbytes, zscale = build_search_index.quantize(zeros, dim)
        self.assertEqual(zscale, 1.0)
        self.assertEqual(struct.unpack(f"<{dim}b", zbytes), (0, 0, 0, 0))

    def test_build_search_index_indexes_fallback_abstract_and_clean_title(self):
        _env.fresh_staging()
        with get_staging_connection() as conn:
            conn.execute("""CREATE TABLE IF NOT EXISTS paper_embeddings (
                paper_id TEXT PRIMARY KEY, model TEXT NOT NULL, text_hash TEXT NOT NULL, dim INTEGER NOT NULL, vec BLOB NOT NULL
            )""")
            conn.execute(
                "INSERT INTO papers (paper_id, title, year, venue_id, venue_name) VALUES ('W1', 'H[subscript 2]O Schr\\\"odinger cat', 2024, 'V1', 'PRX Quantum')"
            )
            conn.execute(
                "INSERT INTO paper_text (paper_id, abstract_fallback) VALUES ('W1', 'Zirconium nitrogen-vacancy magnetometry. Physics Subject Headings (PhySH)Superconductors')"
            )
            conn.commit()

        tmp_path = SCRATCH / "serve.db.tmp"
        if tmp_path.exists():
            tmp_path.unlink()
        with sqlite3.connect(SERVE_TMP_PATH) as serve_conn:
            serve_conn.execute("CREATE TABLE paper_facts (paper_id TEXT PRIMARY KEY, title TEXT)")
            serve_conn.execute("INSERT INTO paper_facts VALUES ('W1', 'H[subscript 2]O Schr\\\"odinger cat')")
            other_served_tables(serve_conn)
            serve_conn.commit()

        build_search_index.main()

        with sqlite3.connect(SERVE_TMP_PATH) as serve_conn:
            hits_fb = serve_conn.execute(
                "SELECT pi.paper_id FROM paper_search ps JOIN paper_index pi ON pi.row = ps.rowid WHERE paper_search MATCH 'zirconium'"
            ).fetchall()
            hits_physh = serve_conn.execute(
                "SELECT pi.paper_id FROM paper_search ps JOIN paper_index pi ON pi.row = ps.rowid WHERE paper_search MATCH 'superconductors'"
            ).fetchall()
            hits_title = serve_conn.execute(
                "SELECT pi.paper_id FROM paper_search ps JOIN paper_index pi ON pi.row = ps.rowid WHERE paper_search MATCH 'H2O'"
            ).fetchall()

        self.assertEqual(hits_fb, [("W1",)])
        self.assertEqual(hits_physh, [])
        self.assertEqual(hits_title, [("W1",)])

    def test_build_search_index_prefers_full_arxiv_abstract_over_aps_popular_summary(self):
        _env.fresh_staging()
        pop_summary = "A brief popular summary describing a quantum processor breakthrough for general readers."
        full_arxiv = (
            "We construct a bosonic cat-code logical memory stabilized by two-photon dissipation and "
            "characterize bit-flip lifetimes exceeding ten milliseconds in a superconducting cavity. "
            "Using parity-preserving syndrome measurements with fluxonium ancillas, we extract bias "
            "ratios above one thousand across detuned parametric drives and verify exponential suppression "
            "of bit-flip errors with increasing mean photon number under realistic thermal populations, "
            "establishing a hardware-efficient building block for fault-tolerant concatenated error correction."
        )
        with get_staging_connection() as conn:
            conn.execute("""CREATE TABLE IF NOT EXISTS paper_embeddings (
                paper_id TEXT PRIMARY KEY, model TEXT NOT NULL, text_hash TEXT NOT NULL, dim INTEGER NOT NULL, vec BLOB NOT NULL
            )""")
            conn.execute(
                "INSERT INTO papers (paper_id, title, year, venue_id, venue_name) VALUES ('W_APS', 'Cat Code Memory', 2024, 'V1', 'PRX Quantum')"
            )
            conn.execute(
                "INSERT INTO paper_text (paper_id, abstract_openalex, arxiv_abstract) VALUES ('W_APS', ?, ?)",
                (pop_summary, full_arxiv),
            )
            conn.commit()

        tmp_path = SCRATCH / "serve.db.tmp"
        if tmp_path.exists():
            tmp_path.unlink()
        with sqlite3.connect(SERVE_TMP_PATH) as serve_conn:
            serve_conn.execute("CREATE TABLE paper_facts (paper_id TEXT PRIMARY KEY, title TEXT)")
            serve_conn.execute("INSERT INTO paper_facts VALUES ('W_APS', 'Cat Code Memory')")
            other_served_tables(serve_conn)
            serve_conn.commit()

        build_search_index.main()
        with sqlite3.connect(SERVE_TMP_PATH) as serve_conn:
            hits = serve_conn.execute(
                "SELECT pi.paper_id FROM paper_search ps JOIN paper_index pi ON pi.row = ps.rowid WHERE paper_search MATCH 'fluxonium'"
            ).fetchall()
        self.assertEqual(hits, [("W_APS",)])

    def test_embed_papers_load_clean_papers_matches_python_and_sorts_by_length(self):
        _env.fresh_staging()
        sample_rows = [
            (
                "W1",
                r"Unbroken $${{{\mathscr{P}}}}{{{\mathscr{T}}}}$$-symmetry &amp; &alpha;-decay of Schr&ouml;dinger cats",
                "We map $\\ensuremath{\\rho}$ on $\\mathrm{Sn}\\text{\\ensuremath{-}}V$ for $t\\ensuremath{\\ge}3$. "
                "1 More Received 25 July 2018 Revised 10 February 2019 DOI: 10.1103/x © 2019 APS",
                None,
                None,
                None,
                "[]",
            ),
            (
                "W2",
                r"Interference in a $${\pmb{\mathbb{Z}}}_{\bf{2}}$$ lattice gauge theory (&mu;s coherence)",
                "Short popular summary for general readers.",
                None,
                None,
                "A" * 600 + " fluxonium superconducting cavity.",
                "[]",
            ),
            (
                "W3",
                r"Simple analytical flux-tuned $\small{iSWAP}$ pulses",
                "This article has been accepted for publication in Physical Review Letters.",
                None,
                "Real scientific abstract text. PACS numbers: 67.85.-d,67.85.Hj.",
                None,
                "[]",
            ),
            (
                "W4",
                "Keyword Only Paper",
                None,
                None,
                None,
                None,
                json.dumps([["Surface Code", 0.9], ["Qubit", 0.8]]),
            ),
        ]
        with get_staging_connection() as conn:
            conn.execute("""CREATE TABLE IF NOT EXISTS paper_embeddings (
                paper_id TEXT PRIMARY KEY, model TEXT NOT NULL, text_hash TEXT NOT NULL, dim INTEGER NOT NULL, vec BLOB NOT NULL
            )""")
            for pid, title, abs_oa, abs_cr, abs_fb, abs_ax, kws in sample_rows:
                conn.execute(
                    "INSERT INTO papers (paper_id, title, year, venue_id, venue_name) VALUES (?, ?, 2024, 'V1', 'PRX Quantum')",
                    (pid, title),
                )
                conn.execute(
                    """INSERT INTO paper_text
                       (paper_id, abstract_openalex, abstract_crossref, abstract_fallback, arxiv_abstract, keywords)
                       VALUES (?, ?, ?, ?, ?, ?)""",
                    (pid, abs_oa, abs_cr, abs_fb, abs_ax, kws),
                )
            conn.commit()

        prefix = "search_document: "
        js_code = (
            "import { loadCleanPapers, sortTodoByLength } from './pipeline/scripts/embed_papers.mjs';"
            "const { rows, noText } = loadCleanPapers(process.argv[1], process.argv[2]);"
            "const sorted = sortTodoByLength(rows);"
            "console.log(JSON.stringify({ rows, noText, sortedIds: sorted.map((r) => r.id) }));"
        )
        proc = subprocess.run(
            ["node", "--input-type=module", "-e", js_code, str(SCRATCH / "staging.db"), prefix],
            cwd=str(_env.ROOT),
            env={**os.environ, "PYTHON": sys.executable},
            check=True,
            capture_output=True,
            text=True,
        )
        js_out = json.loads(proc.stdout)
        self.assertEqual(js_out["noText"], 0)
        by_id = {r["id"]: r["text"] for r in js_out["rows"]}
        expected = {}
        for pid, title, abs_oa, abs_cr, abs_fb, abs_ax, kws in sample_rows:
            expected[pid] = text_utils.clean_paper_text(
                title,
                ab_oa=abs_oa,
                ab_ax=abs_ax,
                ab_cr=abs_cr,
                ab_fb=abs_fb,
                keywords=json.loads(kws),
                document_prefix=prefix,
            )
        self.assertEqual(by_id, expected)
        # Named HTML entities like &alpha;, &ouml;, &mu; must be decoded by Python's html.unescape
        self.assertIn("α-decay", by_id["W1"])
        self.assertIn("Schrödinger", by_id["W1"])
        self.assertIn("μs coherence", by_id["W2"])
        # Length-sorted batching puts shortest texts first (W4 < W3 < W1 < W2)
        lengths = [len(by_id[pid]) for pid in js_out["sortedIds"]]
        self.assertEqual(lengths, sorted(lengths))

    def test_orthogonal_fwht_preserves_inner_products_and_slashes_outlier_quantization_mse(self):
        rng = np.random.default_rng(42)
        dim = 384
        n = 64
        # Anisotropic corpus with strong shared mean + heavy outlier channels (mirrors transformer geometry).
        base_dir = rng.normal(0.0, 0.03, size=(dim,)).astype(np.float32)
        base_dir[0] = 0.72
        base_dir[13] = -0.45
        raw = base_dir[None, :] + rng.normal(0.0, 0.04, size=(n, dim)).astype(np.float32)
        raw[:, 5] += rng.choice([-0.55, 0.55], size=n).astype(np.float32)
        vecs = (raw / np.linalg.norm(raw, axis=1, keepdims=True)).astype(np.float32)
        q = vecs[0]

        # 1. Exact orthogonality: <Q q, Q x> == <q, x> and ||Q x|| == ||x||.
        rot_vecs = build_search_index.orthogonal_rotate(vecs)
        rot_q = build_search_index.orthogonal_rotate(q)
        exact_dots = vecs @ q
        rot_dots = rot_vecs @ rot_q
        self.assertLess(float(np.max(np.abs(exact_dots - rot_dots))), 1e-5)
        self.assertLess(float(np.max(np.abs(np.linalg.norm(rot_vecs, axis=1) - 1.0))), 1e-5)

        # 2. Centered + FWHT int8 reconstruction beats naive int8 quantization by >= 5x in MSE.
        naive_q, naive_scales = build_search_index.quantize_matrix(vecs)
        naive_dots = (naive_q.astype(np.float32) @ q) * naive_scales
        naive_mse = float(np.mean((naive_dots - exact_dots) ** 2))

        fwht_q, fwht_scales, mu, meta = build_search_index.encode_corpus_vectors(vecs)
        self.assertEqual(meta["vec_transform"], build_search_index.VEC_TRANSFORM_NAME)
        fwht_dots = float(q @ mu) + (fwht_q.astype(np.float32) @ rot_q) * fwht_scales
        fwht_mse = float(np.mean((fwht_dots - exact_dots) ** 2))

        self.assertLess(fwht_mse * 5.0, naive_mse, f"expected >=5x MSE reduction: fwht={fwht_mse:.2e}, naive={naive_mse:.2e}")
        self.assertLess(float(np.max(np.abs(fwht_dots - exact_dots))), 3e-3)

    def test_quantize_and_encode_reject_non_finite_and_non_unit_vectors(self):
        with self.assertRaises(ValueError):
            build_search_index.quantize(struct.pack("<4f", 0.5, float("nan"), 0.0, 0.0), 4)
        with self.assertRaises(ValueError):
            build_search_index.quantize(struct.pack("<4f", 0.5, float("inf"), 0.0, 0.0), 4)
        with self.assertRaises(ValueError):
            build_search_index.quantize(struct.pack("<2f", 0.5, 0.5), 4)

        bad_norm = np.ones((2, 384), dtype=np.float32)  # norm = sqrt(384) != 1
        with self.assertRaises(ValueError):
            build_search_index.encode_corpus_vectors(bad_norm)

    def test_build_search_index_stores_fwht_meta_and_curated_topics_instead_of_noisy_concepts(self):
        _env.fresh_staging()
        cfg = embedding.load_config()
        model = embedding.model_id(cfg)
        dim = cfg["dim"]
        rng = np.random.default_rng(7)
        vecs = rng.normal(0.0, 1.0, size=(3, dim)).astype(np.float32)
        vecs /= np.linalg.norm(vecs, axis=1, keepdims=True)

        with get_staging_connection() as conn:
            conn.execute("""CREATE TABLE IF NOT EXISTS paper_embeddings (
                paper_id TEXT PRIMARY KEY, model TEXT NOT NULL, text_hash TEXT NOT NULL, dim INTEGER NOT NULL, vec BLOB NOT NULL
            )""")
            for i, pid in enumerate(("W1", "W2", "W3")):
                conn.execute(
                    "INSERT INTO papers (paper_id, title, year, venue_id, venue_name) VALUES (?, ?, 2024, 'V1', 'PRX Quantum')",
                    (pid, f"Paper {pid}"),
                )
                noisy = json.dumps([["C1", "Underwater Basket Weaving", 1, 0.95]])
                conn.execute(
                    "INSERT INTO paper_text (paper_id, abstract_openalex, concepts) VALUES (?, ?, ?)",
                    (pid, f"Abstract for {pid}.", noisy),
                )
                conn.execute(
                    "INSERT INTO paper_embeddings VALUES (?, ?, ?, ?, ?)",
                    (pid, model, f"hash_{pid}", dim, vecs[i].astype("<f4").tobytes()),
                )
            conn.commit()

        tmp_path = SCRATCH / "serve.db.tmp"
        if tmp_path.exists():
            tmp_path.unlink()
        with sqlite3.connect(SERVE_TMP_PATH) as serve_conn:
            serve_conn.execute("CREATE TABLE paper_facts (paper_id TEXT PRIMARY KEY, title TEXT)")
            serve_conn.execute("CREATE TABLE paper_topics (paper_id TEXT NOT NULL, topic_id TEXT NOT NULL, PRIMARY KEY (paper_id, topic_id))")
            serve_conn.executemany("INSERT INTO paper_facts VALUES (?, ?)", [("W1", "Paper W1"), ("W2", "Paper W2"), ("W3", "Paper W3")])
            serve_conn.executemany(
                "INSERT INTO paper_topics VALUES (?, ?)",
                [
                    ("W1", "information-theory-and-foundations"),
                    ("W1", "information-theory-and-foundations/quantum-foundations"),
                ],
            )
            other_served_tables(serve_conn)
            serve_conn.commit()

        build_search_index.main()

        with sqlite3.connect(SERVE_TMP_PATH) as serve_conn:
            meta = dict(serve_conn.execute("SELECT key, value FROM paper_index_meta").fetchall())
            self.assertEqual(meta["vec_transform"], build_search_index.VEC_TRANSFORM_NAME)
            self.assertEqual(meta["vec_fwht_seed"], str(build_search_index.VEC_FWHT_SEED))
            self.assertEqual(meta["vec_fwht_block"], str(build_search_index.VEC_FWHT_BLOCK))
            mu = np.frombuffer(base64.b64decode(meta["vec_mean"]), dtype="<f4")
            self.assertEqual(mu.shape, (dim,))

            # Reconstruct dot products from SQLite int8 blobs + vec_mean and match exact float32 cosines.
            q_rot = build_search_index.orthogonal_rotate(vecs[0])
            base_bias = float(vecs[0] @ mu)
            stored = serve_conn.execute("SELECT paper_id, vec, vec_scale FROM paper_index ORDER BY paper_id").fetchall()
            for i, (_pid, blob, scale) in enumerate(stored):
                q_int8 = np.frombuffer(blob, dtype=np.int8).astype(np.float32)
                approx = base_bias + float(q_int8 @ q_rot) * scale
                exact = float(vecs[0] @ vecs[i])
                self.assertAlmostEqual(approx, exact, delta=3e-3)

            # Curated taxonomy subtopic terms (Kochen-Specker / contextuality) are indexed; noisy OpenAlex concepts are not.
            hits_curated = serve_conn.execute(
                "SELECT pi.paper_id FROM paper_search ps JOIN paper_index pi ON pi.row = ps.rowid WHERE paper_search MATCH 'contextuality'"
            ).fetchall()
            hits_noisy = serve_conn.execute(
                "SELECT pi.paper_id FROM paper_search ps JOIN paper_index pi ON pi.row = ps.rowid WHERE paper_search MATCH 'underwater'"
            ).fetchall()
            self.assertEqual(hits_curated, [("W1",)])
            self.assertEqual(hits_noisy, [])


if __name__ == "__main__":
    unittest.main()
