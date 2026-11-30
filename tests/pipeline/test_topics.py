import importlib
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import numpy as np

import _env

SCRATCH = _env.init()
from pipeline.core import embedding, publish
from pipeline.topics import classifier, clustering, data, reporting


def make_paper(pid, title, year=2024, venue="PRX Quantum", abstract="", keywords=(), concepts=(), arxiv=()):
    return {
        "id": pid,
        "title": title,
        "year": year,
        "venue": venue,
        "keywords": list(keywords),
        "concepts": list(concepts),
        "topics": [],
        "arxiv": list(arxiv),
        "abstract": abstract,
    }


class TopicDataTests(unittest.TestCase):
    def test_clean_title_and_parse_json(self):
        self.assertEqual(data.clean_title("Shor&amp;apos;s  <i>Algorithm</i> "), "Shor's Algorithm")
        self.assertEqual(data.parse_json('["x"]', []), ["x"])
        self.assertEqual(data.parse_json("{broken", ["fallback"]), ["fallback"])
        self.assertEqual(data.parse_json(None, {}), {})

    def test_load_papers_on_empty_staging_returns_empty_arrays(self):
        _env.fresh_staging()
        papers, E = data.load_papers(SCRATCH / "staging.db", None, "any-model")
        self.assertEqual(papers, [])
        self.assertEqual(E.shape, (0, 0))

    def test_load_papers_uses_crossref_and_fallback_abstracts_and_strips_boilerplate(self):
        import struct
        from pipeline.db.connection import get_staging_connection

        _env.fresh_staging()
        vec = struct.pack("<4f", 1.0, 0.0, 0.0, 0.0)
        with get_staging_connection() as conn:
            conn.execute("""CREATE TABLE IF NOT EXISTS paper_embeddings (
                paper_id TEXT PRIMARY KEY, model TEXT NOT NULL, text_hash TEXT NOT NULL, dim INTEGER NOT NULL, vec BLOB NOT NULL
            )""")
            conn.executemany(
                "INSERT INTO papers (paper_id, title, year, venue_id, venue_name) VALUES (?, ?, 2024, 'V1', 'PRX Quantum')",
                [
                    ("W1", "H[subscript 2]O Schr\\\"odinger cat states"),
                    ("W2", "Crossref Abstract Paper"),
                    ("W3", "Fallback Abstract Paper"),
                ],
            )
            conn.executemany(
                "INSERT INTO paper_text (paper_id, abstract_openalex, abstract_crossref, abstract_fallback) VALUES (?, ?, ?, ?)",
                [
                    ("W1", "Clean core text. Physics Subject Headings (PhySH)Quantum information", None, None),
                    ("W2", None, "Abstract: Crossref core text. © 2024 American Physical Society", None),
                    ("W3", None, None, "Fallback core text from INSPIRE."),
                ],
            )
            conn.executemany(
                "INSERT INTO paper_embeddings VALUES (?, 'test-model', 'h', 4, ?)",
                [("W1", vec), ("W2", vec), ("W3", vec)],
            )
            conn.commit()

        papers, E = data.load_papers(SCRATCH / "staging.db", None, "test-model")
        by_id = {p["id"]: p for p in papers}
        self.assertEqual(E.shape, (3, 4))
        self.assertEqual(by_id["W1"]["title"], "H2O Schrödinger cat states")
        self.assertEqual(by_id["W1"]["abstract"], "Clean core text.")
        self.assertEqual(by_id["W2"]["abstract"], "Crossref core text.")
        self.assertEqual(by_id["W3"]["abstract"], "Fallback core text from INSPIRE.")

        # Marking W3 as a duplicate in staging.duplicate_papers excludes it from load_papers().
        with get_staging_connection() as conn:
            conn.execute("INSERT INTO duplicate_papers (paper_id, canonical_paper_id, doi) VALUES ('W3', 'W1', NULL)")
            conn.commit()
        papers_dedup, E_dedup = data.load_papers(SCRATCH / "staging.db", None, "test-model")
        self.assertEqual([p["id"] for p in papers_dedup], ["W1", "W2"])
        self.assertEqual(E_dedup.shape, (2, 4))

    def test_knn_handles_normal_single_and_empty_inputs(self):
        E = np.array([[1.0, 0.0], [0.9, 0.1], [0.0, 1.0], [-1.0, 0.0]], dtype=np.float32)
        E /= np.linalg.norm(E, axis=1, keepdims=True)
        idx, sim = data.knn(E, 2)
        self.assertEqual(idx.shape, (4, 2))
        self.assertEqual(int(idx[0, 0]), 1)
        self.assertGreater(float(sim[0, 0]), float(sim[0, 1]))

        idx1, sim1 = data.knn(E[:1], 5)
        self.assertEqual(idx1.shape, (1, 0))
        self.assertEqual(sim1.shape, (1, 0))

        idx0, sim0 = data.knn(np.zeros((0, 3), dtype=np.float32), 5)
        self.assertEqual(idx0.shape, (0, 0))
        self.assertEqual(sim0.shape, (0, 0))

    def test_probe_hits_and_paper_texts(self):
        papers = [
            make_paper(
                "P1",
                "Fault-Tolerant Error Correction",
                keywords=[["Surface Code", 0.9]],
                concepts=[["C1", "Quantum error correction", 2, 0.8], ["C2", "Physics", 0, 0.9]],
                arxiv=["quant-ph"],
                abstract="We benchmark logical qubits.",
            ),
            make_paper("P2", "Unrelated Study", keywords=[["Laser", 0.9]], abstract="No error correction here."),
        ]
        probes = {"qec": {"keywords": r"surface code", "arxiv": ["quant-ph"], "concepts": ["Quantum error correction"]}}
        self.assertEqual(data.probe_hits(papers, probes), {"qec": [0]})
        main, abst = data.paper_texts(papers)
        self.assertIn("quantum error correction", main[0])
        self.assertNotIn("physics", main[0])
        self.assertEqual(abst[0], "we benchmark logical qubits.")


class ClusteringTests(unittest.TestCase):
    def test_norm_keyword_relabel_ari_jaccard_distinctness_and_rank(self):
        self.assertEqual(clustering.norm_keyword("Quantum-Optics & Cavities!"), "quantum optic cavity")

        rel = clustering.relabel_by_size(np.array([5, 2, 2, 5, 2]))
        self.assertEqual(rel.tolist(), [1, 0, 0, 1, 0])

        self.assertAlmostEqual(clustering.ari(np.array([0, 0, 1, 1]), np.array([2, 2, 5, 5])), 1.0)
        bj = clustering.best_jaccard(np.array([0, 0, 1, 1]), np.array([0, 1, 1, 1]))
        self.assertAlmostEqual(float(bj[0]), 0.5)
        self.assertAlmostEqual(float(bj[1]), 2 / 3)

        mean_d, per_d = clustering.distinctness([
            [(1.0, "kw:a", 0.5, 2.0)],
            [(1.0, "kw:b", 0.5, 2.0)],
        ])
        self.assertAlmostEqual(mean_d, 1.0)
        self.assertEqual(per_d, [1.0, 1.0])

        rows = [
            {"resolution": 0.5, "eligible": True, "stability": 0.6, "distinctness": 0.5},
            {"resolution": 1.0, "eligible": True, "stability": 0.9, "distinctness": 0.9},
            {"resolution": 2.0, "eligible": False, "stability": 1.0, "distinctness": 1.0},
        ]
        winner = clustering.rank_score(rows, {"stability": 0.5, "distinctness": 0.5})
        self.assertIsNotNone(winner)
        self.assertEqual(winner["resolution"], 1.0)
        self.assertIsNone(rows[2]["score"])

    def test_umap_sigma_matches_target_perplexity_and_handles_zeros(self):
        d_pos = np.array([0.0, 0.2, 0.5, 0.9, 1.4], dtype=np.float32)
        sigma = clustering.umap_sigma(d_pos)
        self.assertTrue(np.isfinite(sigma) and sigma > 0)
        target = max(np.log2(len(d_pos)), 1.5)
        achieved = float(np.exp(-d_pos / sigma).sum())
        self.assertAlmostEqual(achieved, target, places=2)

        sigma_zero = clustering.umap_sigma(np.zeros(5, dtype=np.float32))
        self.assertTrue(np.isfinite(sigma_zero) and sigma_zero > 0)

    def test_mutual_info_metrics_exact_identities_and_vi_metric_axioms(self):
        a = np.array([0, 0, 0, 1, 1, 1, 2, 2, 2])
        b = np.array([5, 5, 5, 2, 2, 2, 9, 9, 9])
        c = np.array([0, 0, 1, 1, 1, 2, 2, 2, 0])
        ami_same, vi_same = clustering.mutual_info_metrics(a, b)
        self.assertAlmostEqual(ami_same, 1.0, places=6)
        self.assertAlmostEqual(vi_same, 0.0, places=6)

        ami_ab, vi_ab = clustering.mutual_info_metrics(a, c)
        ami_ba, vi_ba = clustering.mutual_info_metrics(c, a)
        self.assertAlmostEqual(ami_ab, ami_ba, places=9)
        self.assertAlmostEqual(vi_ab, vi_ba, places=9)

        # Triangle inequality on Variation of Information
        d = np.array([0, 1, 1, 0, 1, 2, 2, 0, 2])
        _, vi_ac = clustering.mutual_info_metrics(a, c)
        _, vi_cd = clustering.mutual_info_metrics(c, d)
        _, vi_ad = clustering.mutual_info_metrics(a, d)
        self.assertLessEqual(vi_ad, vi_ac + vi_cd + 1e-12)

        # Random independent partitions have AMI ~ 0 and positive VI
        rng = np.random.default_rng(123)
        r1 = rng.integers(0, 5, size=500)
        r2 = rng.integers(0, 5, size=500)
        rand_ami, rand_vi = clustering.mutual_info_metrics(r1, r2)
        self.assertLess(abs(rand_ami), 0.05)
        self.assertGreater(rand_vi, 3.0)

    def test_dirichlet_log_odds_and_parent_background_separate_sibling_subtopics(self):
        # 20 corpus papers: 10 in parent topic (5 surface-code, 5 cat-code), 10 outside.
        toks = (
            [{"kw:quantum", "kw:surface_code"} for _ in range(5)]
            + [{"kw:quantum", "kw:bosonic_cat"} for _ in range(5)]
            + [{"kw:unrelated"} for _ in range(10)]
        )
        df = {}
        for ts in toks:
            for t in ts:
                df[t] = df.get(t, 0) + 1
        labels = np.array([0] * 5 + [1] * 5)
        parent_ids = np.arange(10)
        terms = clustering.cluster_terms(labels, toks, df, len(toks), members=parent_ids, top=5)
        sub0_tokens = [t for _, t, _, _ in terms[0]]
        sub1_tokens = [t for _, t, _, _ in terms[1]]
        self.assertIn("kw:surface_code", sub0_tokens)
        self.assertNotIn("kw:quantum", sub0_tokens)
        self.assertIn("kw:bosonic_cat", sub1_tokens)
        self.assertNotIn("kw:quantum", sub1_tokens)

        # Variance stabilization: 50/100 beats 3/6 at identical 50% empirical share
        z_small = clustering.dirichlet_log_odds_z(3, 6, 10, 100, 0.1, alpha0=10.0)
        z_large = clustering.dirichlet_log_odds_z(50, 100, 60, 200, 0.1, alpha0=10.0)
        self.assertGreater(z_large, z_small)

    def test_rank_score_tie_symmetry_noise_floor_and_pareto_frontier(self):
        # Ties must produce identical scores regardless of order
        tied = [
            {"resolution": 0.5, "eligible": True, "stability": 0.8, "distinctness": 0.7},
            {"resolution": 1.0, "eligible": True, "stability": 0.8, "distinctness": 0.7},
        ]
        clustering.rank_score(tied, {"stability": 0.5, "distinctness": 0.5})
        self.assertAlmostEqual(tied[0]["score"], tied[1]["score"], places=9)

        # Noise-floor protection: span < 0.01 collapses to neutral 0.5 instead of 0.0 vs 1.0
        noisy = [
            {"resolution": 0.5, "eligible": True, "stability": 0.800, "distinctness": 0.90},
            {"resolution": 1.0, "eligible": True, "stability": 0.803, "distinctness": 0.60},
        ]
        w = clustering.rank_score(noisy, {"stability": 0.6, "distinctness": 0.4})
        self.assertEqual(w["resolution"], 0.5)  # distinctness (real spread) wins over 0.003 stability noise

        # Pareto frontier tagging
        pareto_rows = [
            {"resolution": 0.5, "eligible": True, "stability": 0.9, "distinctness": 0.5},
            {"resolution": 1.0, "eligible": True, "stability": 0.5, "distinctness": 0.9},
            {"resolution": 1.5, "eligible": True, "stability": 0.6, "distinctness": 0.4},  # dominated by 0.5
        ]
        clustering.rank_score(pareto_rows, {"stability": 0.5, "distinctness": 0.5})
        self.assertTrue(pareto_rows[0]["pareto"])
        self.assertTrue(pareto_rows[1]["pareto"])
        self.assertFalse(pareto_rows[2]["pareto"])


class EmbeddingGeometryTests(unittest.TestCase):
    def test_all_but_the_top_collapses_anisotropic_cone_and_persists(self):
        rng = np.random.default_rng(42)
        common = np.zeros(16, dtype=np.float32)
        common[0] = 3.0
        E = embedding.l2_normalize(common[None, :] + 0.35 * rng.standard_normal((80, 16)).astype(np.float32))

        before = embedding.isotropy_stats(E)
        geom = embedding.fit_geometry(E, d0=1, model="test-model")
        Ec = embedding.transform_embeddings(E, geom, normalize=True)
        after = embedding.isotropy_stats(Ec)

        self.assertGreater(before["mean_cos"], 0.80)
        self.assertLess(abs(after["mean_cos"]), 0.08)
        self.assertTrue(np.allclose(np.linalg.norm(Ec, axis=1), 1.0, atol=1e-5))
        self.assertFalse(np.isnan(Ec).any())

        # Deterministic sign canonicalization and atomic JSON round-trip
        geom2 = embedding.fit_geometry(E, d0=1, model="test-model")
        self.assertEqual(geom["components"], geom2["components"])
        with tempfile.TemporaryDirectory(prefix="qatalogue-geom-") as td:
            p = Path(td) / "embedding_geometry.json"
            embedding.save_geometry(p, geom)
            loaded = embedding.load_geometry(p)
            self.assertEqual(loaded["d0"], 1)
            self.assertTrue(np.allclose(embedding.transform_embeddings(E, loaded), Ec, atol=1e-6))

    def test_transform_embeddings_guards_degenerate_identical_vectors(self):
        E = np.tile(np.array([1.0, 0.0, 0.0, 0.0], dtype=np.float32), (5, 1))
        geom = embedding.fit_geometry(E, d0=1)
        Ec = embedding.transform_embeddings(E, geom, normalize=True)
        self.assertFalse(np.isnan(Ec).any())
        self.assertTrue(np.allclose(np.linalg.norm(Ec, axis=1), 1.0, atol=1e-5))

    def test_csls_knn_penalizes_hub_and_handles_edge_cases(self):
        # Hub at index 0 sits close to a tight cluster (1..5); isolated peer pair at (6, 7) has lower r_k.
        # Point 6 has equal raw cosine (~0.8) to hub 0 and peer 7, yet CSLS prefers peer 7 over hub 0.
        base = np.zeros((8, 4), dtype=np.float32)
        base[0] = [1.0, 0.0, 0.0, 0.0]
        for i in range(1, 6):
            base[i] = [0.99, 0.05 * i, 0.0, 0.0]
        base[6] = [0.75, 0.0, 0.66, 0.0]
        base[7] = [0.20, 0.0, 0.98, 0.0]
        E = embedding.l2_normalize(base)
        # Raw cosine: cos(6, 0) = 0.75 vs cos(6, 7) ≈ 0.797; adjust 7 slightly so cos(6, 0) > cos(6, 7)
        base[7] = [0.0, 0.0, 1.0, 0.0]  # cos(6, 7) = 0.66 < cos(6, 0) = 0.75
        E = embedding.l2_normalize(base)
        raw_idx, _ = data.knn(E, 2)
        csls_idx, _ = embedding.csls_knn(E, 2, k_csls=3)
        self.assertEqual(int(raw_idx[6, 0]), 0)
        self.assertEqual(int(csls_idx[6, 0]), 7)

        # Edge cases: empty & single vector
        i0, s0 = embedding.csls_knn(np.zeros((0, 4), dtype=np.float32), 5)
        self.assertEqual(i0.shape, (0, 0))
        self.assertEqual(s0.shape, (0, 0))
        i1, s1 = embedding.csls_knn(E[:1], 5)
        self.assertEqual(i1.shape, (1, 0))
        self.assertEqual(s1.shape, (1, 0))


class ClassifierAndReportingTests(unittest.TestCase):
    def test_build_features_handles_unseeded_subtopic_without_nan(self):
        tax = {
            "topics": [{
                "id": "T1",
                "name": "Computing",
                "subtopics": [
                    {"id": "S1", "name": "Circuits", "rules": {"keywords": r"qubit circuit"}},
                    {"id": "S2", "name": "Unmatched", "rules": {"keywords": r"nevermatchesanywhere"}},
                ],
            }],
            "platforms": [],
        }
        subs = classifier.subtopic_table(tax)
        papers = [
            make_paper("P1", "Superconducting Qubit Circuit Design", abstract="Low noise gates."),
            make_paper("P2", "Another Qubit Circuit Study", abstract="Two-qubit entangling gate."),
            make_paper("P3", "Photonic Interferometry", abstract="Linear optical elements."),
            make_paper("P4", "Quantum Sensing with NV Centres", abstract="Magnetic field sensitivity."),
        ]
        E = np.array([
            [1.0, 0.0, 0.0],
            [0.95, 0.3, 0.0],
            [0.1, 1.0, 0.0],
            [0.0, 0.1, 1.0],
        ], dtype=np.float32)
        E /= np.linalg.norm(E, axis=1, keepdims=True)
        F, seed_counts, main_texts = classifier.build_features(papers, E, subs)
        self.assertEqual(len(main_texts), 4)
        self.assertEqual(seed_counts.tolist(), [2, 0])
        for feat in classifier.FEATURES:
            self.assertFalse(np.isnan(F[feat]).any(), f"NaN in feature {feat}")

    def test_tune_thresholds_honors_explicit_floor_without_mutating_global(self):
        tax = {
            "topics": [{
                "id": "T1",
                "name": "Computing",
                "subtopics": [{"id": "S1", "name": "Circuits", "rules": {"keywords": r"qubit"}}],
            }],
            "platforms": [],
        }
        subs = classifier.subtopic_table(tax)
        key_papers = [
            {"paper_id": "P1", "labels": ["T1/S1"]},
            {"paper_id": "P2", "labels": []},
        ]
        Y, M = classifier.label_matrix(key_papers, subs)
        P = np.array([[0.85], [0.20]], dtype=np.float32)
        before_floor = classifier.TAU_MIN_FLOOR
        _, tau, tau_min, _ = classifier.tune_thresholds(P, Y, M, subs, key_papers, tau_min_floor=0.6)
        self.assertGreaterEqual(tau_min, 0.6)
        self.assertGreaterEqual(tau, 0.3)
        self.assertEqual(classifier.TAU_MIN_FLOOR, before_floor)

    def test_build_features_loo_removes_seed_self_inclusion_bias(self):
        tax = {
            "topics": [{
                "id": "T1",
                "name": "Quantum",
                "subtopics": [
                    {"id": "S1", "name": "TwoSeed", "rules": {"keywords": r"alpha"}},
                    {"id": "S2", "name": "OneSeed", "rules": {"keywords": r"beta"}},
                ],
            }],
            "platforms": [],
        }
        subs = classifier.subtopic_table(tax)
        papers = [
            make_paper("P0", "Alpha study one"),
            make_paper("P1", "Alpha study two"),
            make_paper("P2", "Beta sole study"),
            make_paper("P3", "Other topic gamma"),
        ]
        E = embedding.l2_normalize(np.array([
            [1.0, 0.0, 0.0, 0.0],
            [0.2, 0.98, 0.0, 0.0],
            [0.0, 0.0, 1.0, 0.0],
            [0.0, 0.0, 0.0, 1.0],
        ], dtype=np.float32))
        geom = embedding.fit_geometry(E, d0=0)
        Ec = embedding.transform_embeddings(E, geom, normalize=True)
        F, seed_counts, _ = classifier.build_features(papers, E, subs, geometry=geom)
        self.assertEqual(seed_counts.tolist(), [2, 1])
        # Single-seed paper P2 leaves out itself -> similarity 0.0 (not 1.0)
        self.assertAlmostEqual(float(F["sim_c"][2, 1]), 0.0, places=5)
        # Two-seed papers P0 and P1 leave out themselves -> each compares only against the other seed
        expected_cos = float(Ec[0] @ Ec[1])
        self.assertAlmostEqual(float(F["sim_c"][0, 0]), expected_cos, places=5)
        self.assertAlmostEqual(float(F["sim_c"][1, 0]), expected_cos, places=5)
        self.assertEqual(F["ood"].shape, (4, len(classifier.OOD_FEATURES)))
        self.assertFalse(np.isnan(F["ood"]).any())

    def test_fit_logistic_armijo_converges_and_respects_non_negative_constraints(self):
        rng = np.random.default_rng(11)
        X = rng.standard_normal((120, 2))
        logits = -0.3 + 2.5 * X[:, 0] - 1.8 * X[:, 1]
        y = (logits > 0).astype(np.float64)

        w_free = classifier.fit_logistic(X, y, l2=1.0)
        self.assertTrue(np.all(np.isfinite(w_free)))
        self.assertGreater(w_free[1], 0.5)
        self.assertLess(w_free[2], -0.5)

        w_nn = classifier.fit_logistic(X, y, l2=1.0, non_negative_idx=[1, 2])
        self.assertTrue(np.all(np.isfinite(w_nn)))
        self.assertGreater(w_nn[1], 0.5)
        self.assertGreaterEqual(w_nn[2], 0.0)

        # Single-class labels return finite Jeffreys-smoothed intercept
        w_const = classifier.fit_logistic(X, np.ones(len(X)), l2=1.0)
        self.assertTrue(np.all(np.isfinite(w_const)))
        self.assertGreater(w_const[0], 0.0)
        self.assertTrue(np.allclose(w_const[1:], 0.0))

    def test_evaluate_masks_false_negatives_and_computes_brier_and_ece(self):
        subs = [
            {"id": "T1/S1", "topic": "T1", "name": "S1"},
            {"id": "T1/S2", "topic": "T1", "name": "S2"},
        ]
        key_papers = [{"paper_id": "P1", "labels": ["T1/S1"]}]
        Y = np.array([[1.0, 1.0]], dtype=np.float32)
        M = np.array([[1.0, 0.0]], dtype=np.float32)  # S2 is masked out
        A = np.array([[True, False]])
        P = np.array([[0.9, 0.1]], dtype=np.float32)
        ev = classifier.evaluate(A, P, Y, M, subs, key_papers)
        self.assertEqual(ev["subtopic_prf"], (1.0, 1.0, 1.0))
        self.assertAlmostEqual(ev["brier"], 0.01, places=6)
        self.assertAlmostEqual(ev["ece"], 0.10, places=6)

    def test_stratified_multilabel_folds_balances_rare_labels_and_no_topic(self):
        n = 50
        Y = np.zeros((n, 4), dtype=np.float32)
        # 40 in-scope papers across 4 labels including rare labels (5 examples and 3 examples)
        Y[:25, 0] = 1
        Y[15:40, 1] = 1
        Y[:5, 2] = 1   # 5 examples -> 1 per fold
        Y[5:8, 3] = 1  # 3 examples -> 3 distinct folds
        # 10 out-of-scope papers (rows 40..49) -> 2 per fold
        folds = classifier.stratified_multilabel_folds(Y, n_folds=5, seed=7)
        self.assertEqual(len(folds), n)
        fold_sizes = [int((folds == f).sum()) for f in range(5)]
        self.assertTrue(all(9 <= sz <= 11 for sz in fold_sizes), f"Unbalanced fold sizes: {fold_sizes}")
        self.assertEqual(len(set(folds[:5].tolist())), 5)
        self.assertEqual(len(set(folds[5:8].tolist())), 3)
        no_topic_counts = [int((folds[40:] == f).sum()) for f in range(5)]
        self.assertEqual(no_topic_counts, [2, 2, 2, 2, 2])

    def test_two_stage_classifier_monotone_ood_calibration_and_random_intercepts(self):
        rng = np.random.default_rng(19)
        subs = [
            {"id": "T1/S0", "topic": "T1", "name": "Frequent"},
            {"id": "T1/S1", "topic": "T1", "name": "Medium"},
            {"id": "T2/S2", "topic": "T2", "name": "Rare"},
        ]
        n_in, n_ood = 90, 30
        n = n_in + n_ood
        m = 3
        d = len(classifier.FEATURES)
        X = rng.normal(0.0, 0.4, size=(n, m, d)).astype(np.float32)
        OOD = np.zeros((n, len(classifier.OOD_FEATURES)), dtype=np.float32)
        key_papers = []

        # Assign different subtopic prevalences among in-scope papers (S0 frequent, S1 medium, S2 rare)
        for i in range(n_in):
            labs = []
            if i < 55:
                labs.append("T1/S0")
                X[i, 0, [0, 1, 2, 3, 4]] += np.array([1.6, 1.5, 1.4, 1.2, 0.8])
            if 40 <= i < 78:
                labs.append("T1/S1")
                X[i, 1, [0, 1, 2, 3, 4]] += np.array([1.6, 1.5, 1.4, 1.2, 0.8])
            if 78 <= i < 90:
                labs.append("T2/S2")
                X[i, 2, [0, 1, 2, 3, 4]] += np.array([1.6, 1.5, 1.4, 1.2, 0.8])
            key_papers.append({"paper_id": f"P{i}", "labels": labs})
            OOD[i] = np.array([0.75, 1.8, 0.35, 0.80, -0.25, 0.70, 1.0]) + rng.normal(0, 0.08, 7)

        for i in range(n_in, n):
            key_papers.append({"paper_id": f"P{i}", "labels": []})
            OOD[i] = np.array([0.05, -0.4, 0.03, 0.12, -0.92, 0.02, 0.0]) + rng.normal(0, 0.08, 7)

        Y, M = classifier.label_matrix(key_papers, subs)
        mod = classifier.fit_two_stage_model(X, OOD, Y, M, key_papers)

        # Stage-1 OOD feature weights are strictly non-negative (never inverted)
        self.assertTrue(np.all(mod["ood"]["w"][1:] >= 0.0))

        # Empirical-Bayes per-subtopic intercepts sum to ~0 and reflect prevalence ordering (S0 > S2)
        alpha = mod["conditional"]["alpha"]
        self.assertAlmostEqual(float(alpha.sum()), 0.0, places=3)
        self.assertGreater(float(alpha[0]), float(alpha[2]))

        # Out-of-fold predictions + threshold tuning achieve high F1 and low calibration error
        P_oof, Ps_oof = classifier.oof_two_stage_predictions(X, OOD, Y, M, key_papers, n_folds=5, seed=7)
        self.assertGreater(float(Ps_oof[:n_in].mean()), 0.80)
        self.assertLess(float(Ps_oof[n_in:].mean()), 0.25)

        _, tau, tau_min, tau_scope, ev = classifier.tune_two_stage_thresholds(P_oof, Ps_oof, Y, M, subs, key_papers)
        self.assertGreater(ev["subtopic_prf"][2], 0.85)
        self.assertGreater(ev["no_topic_prf"][2], 0.85)
        self.assertLess(ev["brier"], 0.08)
        self.assertLess(ev["ece"], 0.12)

        # Report generation renders v2 calibration, OOD weights, and Empirical-Bayes intercepts cleanly
        with tempfile.TemporaryDirectory(prefix="qatalogue-rep-") as td:
            rep = Path(td) / "assignment_report.md"
            mo = {
                "generated_at": "2026-01-01 00:00 UTC",
                "tau": tau,
                "tau_min": tau_min,
                "tau_scope": tau_scope,
                "stats": {"papers": n, "assigned": n_in, "no_topic": n_ood, "labels_per_paper": 1.1},
                "eval_random": ev,
                "platform_prf": [1.0, 1.0, 1.0],
                "ood_weights": dict(zip(["bias"] + classifier.OOD_FEATURES, map(float, mod["ood"]["w"]))),
                "weights": {"bias": mod["conditional"]["bias"], **dict(zip(classifier.FEATURES, map(float, mod["conditional"]["w"])))},
                "subtopic_biases": {subs[j]["id"]: float(alpha[j]) for j in range(m)},
                "per_subtopic_cv": [
                    {"id": s["id"], "name": s["name"], "support": 20, "precision": 0.9, "recall": 0.9, "f1": 0.9, "seeds": 10}
                    for s in subs
                ],
            }
            reporting.write_assignment_report(rep, mo, subs, np.array([50, 35, 12]), n)
            txt = rep.read_text(encoding="utf-8")
            self.assertIn("Stage-1 OOD gate", txt)
            self.assertIn("Brier / ECE", txt)
            self.assertIn("Empirical-Bayes", txt)

    def test_detect_platforms_and_reporting_helpers(self):
        tax = json.loads(data.TAXONOMY_PATH.read_text(encoding="utf-8"))
        plat_rules = {p["id"]: p["rules"] for p in tax["platforms"]}
        papers = [
            make_paper("P1", "Rydberg atom array simulator"),
            make_paper("P2", "Exciton polariton condensate in atom array"),
            make_paper("P3", "Quantum dot single-photon emitter"),
            make_paper("P4", "Quantum dot laser threshold"),
        ]
        main, _ = data.paper_texts(papers)
        plats = classifier.detect_platforms(papers, plat_rules, main)
        self.assertEqual(plats[0].get("neutral_atom"), "cold-atom keywords")
        self.assertNotIn("neutral_atom", plats.get(1, {}))
        self.assertEqual(plats[2].get("spin_semiconductor"), "quantum-dot keywords")
        self.assertNotIn("spin_semiconductor", plats.get(3, {}))

        self.assertEqual(reporting.no_nan({"x": float("nan"), "y": [1.5, float("nan")]}), {"x": None, "y": [1.5, None]})
        with tempfile.TemporaryDirectory(prefix="qatalogue-tax-") as td:
            out_path = Path(td) / "nested" / "taxonomy.json"
            publish.export_public_taxonomy({"topics": [], "platforms": []}, out_path)
            self.assertEqual(json.loads(out_path.read_text()), {"topics": [], "platforms": []})

    def test_taxonomy_regexes_reject_physics_false_friends(self):
        tax = json.loads(data.TAXONOMY_PATH.read_text(encoding="utf-8"))
        subs = {s["id"]: s["rx"] for s in classifier.subtopic_table(tax)}
        false_friends = {
            "ultracold-gases-and-quantum-matter/bose-gases-and-condensates": [
                "proton beam spectroscopy",
                "synchrotron radiation source",
                "cyclotron frequency",
            ],
            "information-theory-and-foundations/resource-theories": [
                "platinum catalyst for hydrogen evolution",
                "heterogeneous catalysis on gold surfaces",
            ],
            "information-theory-and-foundations/causal-structure-and-reference-frames": [
                "dynamics in a rotating reference frame",
            ],
            "information-theory-and-foundations/bell-nonlocality": [
                "hardy species of optical materials",
                "authored by J. Hardy",
            ],
            "ultracold-gases-and-quantum-matter/topological-phases": [
                "canyon-shaped waveguide geometry",
            ],
            "qubit-hardware-and-control/superconducting-devices": [
                "squidgy polymer membrane",
            ],
        }
        true_positives = {
            "ultracold-gases-and-quantum-matter/bose-gases-and-condensates": ["dipolar roton instability", "rotons in dipolar gases"],
            "information-theory-and-foundations/resource-theories": ["quantum catalysis in entanglement", "catalytic transformation of coherence"],
            "information-theory-and-foundations/causal-structure-and-reference-frames": ["quantum reference frame covariance", "reference frame alignment"],
            "information-theory-and-foundations/bell-nonlocality": ["Hardy's paradox violation", "Hardy nonlocality test"],
            "ultracold-gases-and-quantum-matter/topological-phases": ["non-Abelian anyons", "anyonic braiding"],
            "qubit-hardware-and-control/superconducting-devices": ["rf-SQUID magnetometer", "dc SQUIDs"],
        }
        for sub_id, negatives in false_friends.items():
            rx = subs[sub_id]
            for text in negatives:
                self.assertIsNone(rx.search(text), f"{sub_id} falsely matched {text!r}")
        for sub_id, positives in true_positives.items():
            rx = subs[sub_id]
            for text in positives:
                self.assertIsNotNone(rx.search(text), f"{sub_id} failed to match {text!r}")

    def test_assign_topics_does_not_require_igraph_or_leidenalg(self):
        with mock.patch.dict(sys.modules, {"igraph": None, "leidenalg": None}):
            importlib.reload(data)
            importlib.reload(classifier)
            importlib.reload(reporting)
            import pipeline.scripts.assign_topics as assign_topics
            importlib.reload(assign_topics)
            self.assertTrue(callable(assign_topics.main))

    def test_validate_answer_key_overlap_rejects_empty_or_unlabelled_scope(self):
        import pipeline.scripts.assign_topics as assign_topics

        with self.assertRaisesRegex(ValueError, "Not enough papers"):
            assign_topics.validate_answer_key_overlap([], [])

        # Enough matched papers, but none with a subtopic-level training label
        random_only = [{"paper_id": f"W{i}", "why_sampled": "random", "labels": ["T1/S1"]} for i in range(6)]
        with self.assertRaisesRegex(ValueError, "Not enough papers"):
            assign_topics.validate_answer_key_overlap(random_only, [])

        unlabelled_train = [{"paper_id": f"W{i}", "why_sampled": "seed", "labels": []} for i in range(5)]
        with self.assertRaisesRegex(ValueError, "Not enough papers"):
            assign_topics.validate_answer_key_overlap(unlabelled_train, unlabelled_train)

        valid_train = [{"paper_id": f"W{i}", "why_sampled": "seed", "labels": ["T1/S1"]} for i in range(5)]
        assign_topics.validate_answer_key_overlap(valid_train, valid_train)

    def test_scope_gate_features_contrast_threshold_exemption_overrides_and_reporting(self):
        import struct
        from pipeline.db.connection import get_staging_connection
        from pipeline.scripts import assign_topics, audit_scope_counts, sample_scope_audit

        # 1. Explicit in_scope boolean vs fallback to bool(labels).
        self.assertTrue(classifier.answer_key_in_scope({"labels": ["T1/S1"]}))
        self.assertFalse(classifier.answer_key_in_scope({"labels": []}))
        self.assertTrue(classifier.answer_key_in_scope({"in_scope": True, "labels": []}))
        self.assertFalse(classifier.answer_key_in_scope({"in_scope": False, "labels": ["T1/S1"]}))

        # 2. Scope base feature extraction (platform, quant-ph, OpenAlex core primary/any/score).
        papers = [
            {
                **make_paper("P_Q", "Spin qubit readout", venue="Physical Review B", arxiv=["quant-ph"]),
                "venue_id": "S4210237713",
                "arxiv_primary": "quant-ph",
                "topics": [{"id": "https://openalex.org/T10682", "name": "QC", "score": 0.92}],
            },
            {
                **make_paper("P_OOD", "Perovskite solar cell", venue="Applied Physics Letters", arxiv=["cond-mat.mtrl-sci"]),
                "venue_id": "S105243760",
                "arxiv_primary": "cond-mat.mtrl-sci",
                "topics": [{"id": "https://openalex.org/T10022", "name": "Semi", "score": 0.95}],
            },
        ]
        ood_mat = np.zeros((2, len(classifier.OOD_FEATURES)), dtype=np.float32)
        base = classifier.build_scope_base_features(
            ood_mat, papers, {0: {"spin_semiconductor": "rules"}}, core_topic_ids=("T10020", "T10682"),
        )
        self.assertEqual(base.shape, (2, len(classifier.OOD_FEATURES) + len(classifier.SCOPE_EXTRA_FEATURES)))
        # P_Q gets platform=1, quant-ph=1, oa_core_primary=1, oa_core_any=1, oa_core_score=0.92
        np.testing.assert_allclose(base[0, -5:], [1.0, 1.0, 1.0, 1.0, 0.92], atol=1e-5)
        # P_OOD gets zeros on all 5 QIST positive indicators
        np.testing.assert_allclose(base[1, -5:], [0.0, 0.0, 0.0, 0.0, 0.0], atol=1e-5)

        # 3. Leakage-free LOO contrast + monotone scope model + 95% recall threshold selection.
        rng = np.random.default_rng(23)
        n_pos, n_neg = 60, 20
        n_tot = n_pos + n_neg
        Ec = np.zeros((n_tot, 4), dtype=np.float32)
        Ec[:n_pos] = [1.0, 0.0, 0.0, 0.0]
        Ec[n_pos:] = [0.0, 1.0, 0.0, 0.0]
        Ec = embedding.l2_normalize(Ec + 0.15 * rng.standard_normal((n_tot, 4)).astype(np.float32))
        y_scope = np.array([1.0] * n_pos + [0.0] * n_neg, dtype=np.float64)
        base_dim = len(classifier.OOD_FEATURES) + len(classifier.SCOPE_EXTRA_FEATURES)
        scope_base = np.zeros((n_tot, base_dim), dtype=np.float32)
        scope_base[:n_pos] = 0.8 + rng.normal(0.0, 0.1, size=(n_pos, base_dim))
        scope_base[n_pos:] = 0.1 + rng.normal(0.0, 0.1, size=(n_neg, base_dim))

        contrast_loo, mu_pos, mu_neg = classifier.compute_ood_contrast(Ec, y_scope, Ec, is_train_self=True)
        self.assertIsNotNone(mu_pos)
        self.assertIsNotNone(mu_neg)
        self.assertGreater(float(contrast_loo[:n_pos].mean()), 0.5)
        self.assertLess(float(contrast_loo[n_pos:].mean()), -0.5)

        smod = classifier.fit_scope_model(scope_base, Ec, y_scope)
        self.assertTrue(np.all(smod["w"][1:] >= 0.0))
        P_oof = classifier.oof_scope_predictions(scope_base, Ec, y_scope, n_folds=5, seed=7)
        tau_s, ev_s = classifier.tune_scope_threshold(P_oof, y_scope, min_qist_recall=0.95)
        self.assertTrue(ev_s["threshold_met"])
        self.assertGreaterEqual(ev_s["qist_prf"][1], 0.95)
        self.assertGreater(ev_s["ood_prf"][2], 0.90)
        self.assertGreater(tau_s, 0.1)
        self.assertLess(tau_s, 0.9)

        # Insufficient negatives falls back cleanly to tau=0.0 (keep all).
        tau_fb, ev_fb = classifier.tune_scope_threshold(P_oof[:n_pos], np.ones(n_pos), min_qist_recall=0.95)
        self.assertEqual(tau_fb, 0.0)
        self.assertEqual(ev_fb.get("fallback_reason"), "insufficient_negatives")

        # 4. resolve_paper_scope: dedicated QIST exempt, overrides win, broad venues gated.
        res_papers = [
            {"id": "W_DED", "venue_id": "S_DED", "venue": "PRX Quantum"},
            {"id": "W_GEN_OK", "venue_id": "S_GEN", "venue": "Physical Review B"},
            {"id": "W_GEN_NO", "venue_id": "S_GEN", "venue": "Applied Physics Letters"},
            {"id": "W_OV_IN", "venue_id": "S_GEN", "venue": "Applied Physics Letters"},
            {"id": "W_OV_OUT", "venue_id": "S_DED", "venue": "PRX Quantum"},
        ]
        p_scores = np.array([0.05, 0.88, 0.12, 0.10, 0.99], dtype=np.float32)
        overrides = {
            "W_OV_IN": {"in_scope": True, "reason": "manual keep"},
            "W_OV_OUT": {"in_scope": False, "reason": "manual drop"},
        }
        srows, mask = assign_topics.resolve_paper_scope(res_papers, p_scores, 0.50, frozenset({"S_DED"}), overrides)
        self.assertEqual(mask.tolist(), [True, True, False, True, False])
        self.assertEqual(srows[0], ("W_DED", 1, 1.0, "dedicated_venue"))
        self.assertEqual(srows[1][1], 1)
        self.assertEqual(srows[1][3], "model")
        self.assertEqual(srows[2][1], 0)
        self.assertEqual(srows[2][3], "model:out_of_scope")
        self.assertEqual(srows[3][3], "override: manual keep")
        self.assertEqual(srows[4][3], "override: manual drop")

        # 5. write_scope_report renders key sections cleanly.
        with tempfile.TemporaryDirectory(prefix="qatalogue-scope-rep-") as td:
            rep_path = Path(td) / "scope_report.md"
            reporting.write_scope_report(rep_path, {
                "generated_at": "2026-11-30 00:00 UTC",
                "tau_serve_scope": tau_s,
                "min_qist_recall": 0.95,
                "scope_weights": dict(zip(["bias"] + classifier.SCOPE_FEATURES, map(float, smod["w"]))),
                "stats": {
                    "total_papers": 5, "in_scope": 3, "out_of_scope": 2,
                    "dedicated_kept": 1, "general_kept": 1, "override_included": 1,
                    "general_excluded": 1, "override_excluded": 1,
                },
                "eval_train_oof": ev_s,
                "eval_random_general": ev_s,
                "per_venue": [{"venue": "Physical Review B", "policy": "broad-scope", "total": 10, "kept": 8, "excluded": 2}],
                "borderline": [{"paper_id": "W_B1", "venue": "Physical Review B", "title": "Borderline", "p_scope": tau_s, "in_scope": True}],
            })
            txt = rep_path.read_text(encoding="utf-8")
            self.assertIn("# QIST scope gate report", txt)
            self.assertIn("Physical Review B", txt)
            self.assertIn("W_B1", txt)

        # 6. load_papers(exclude_out_of_scope=True) filters paper_scope.in_scope = 0 rows.
        _env.fresh_staging()
        vec = struct.pack("<4f", 1.0, 0.0, 0.0, 0.0)
        with get_staging_connection() as conn:
            conn.executemany(
                "INSERT INTO papers (paper_id, title, year, venue_id, venue_name) VALUES (?, ?, 2024, 'S4210195673', 'PRX Quantum')",
                [("W_IN", "In Scope Paper"), ("W_OUT", "Out Of Scope Paper")],
            )
            conn.executemany(
                "INSERT INTO paper_text (paper_id, abstract_openalex) VALUES (?, ?)",
                [("W_IN", "Qubit circuit."), ("W_OUT", "Perovskite LED.")],
            )
            conn.executemany(
                "INSERT INTO paper_embeddings VALUES (?, 'test-model', 'h', 4, ?)",
                [("W_IN", vec), ("W_OUT", vec)],
            )
            conn.execute("CREATE TABLE paper_scope (paper_id TEXT PRIMARY KEY, in_scope INTEGER NOT NULL, p_scope REAL, reason TEXT NOT NULL)")
            conn.executemany(
                "INSERT INTO paper_scope VALUES (?, ?, ?, ?)",
                [("W_IN", 1, 0.95, "model"), ("W_OUT", 0, 0.05, "model:out_of_scope")],
            )
            conn.commit()
        p_all, _ = data.load_papers(SCRATCH / "staging.db", None, "test-model", exclude_out_of_scope=False)
        p_kept, _ = data.load_papers(SCRATCH / "staging.db", None, "test-model", exclude_out_of_scope=True)
        self.assertEqual([p["id"] for p in p_all], ["W_IN", "W_OUT"])
        self.assertEqual([p["id"] for p in p_kept], ["W_IN"])

        # 7. audit_scope_counts inclusion-exclusion and sample_scope_audit stratification.
        fake_client = mock.Mock()
        fake_client.get_json.side_effect = [
            {"meta": {"count": 100}},
            {"meta": {"count": 60}},
            {"meta": {"count": 25}},
        ]
        from pipeline.core.scope import Venue
        self.assertEqual(
            audit_scope_counts.union_count(fake_client, Venue("S1", "PRB", True), 2024, 2025, ["T10020"], ["T11804"]),
            135,
        )
        with tempfile.TemporaryDirectory(prefix="qatalogue-sample-") as td:
            key_file = Path(td) / "key.json"
            key_file.write_text(json.dumps({"papers": [{"paper_id": "W_IN"}]}), encoding="utf-8")
            batch = sample_scope_audit.sample_general_venues(SCRATCH / "staging.db", key_file, per_venue=5)
            self.assertEqual([b["paper_id"] for b in batch], ["W_OUT"])


if __name__ == "__main__":
    unittest.main()
