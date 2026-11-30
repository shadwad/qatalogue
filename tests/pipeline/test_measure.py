import unittest

import networkx as nx

import _env

_env.init()
from pipeline.core.author import AuthorRecord
from pipeline.scripts.measure_merges import (
    analyze_merges,
    b_cubed,
    ceaf_metrics,
    score,
    split_lump_metrics,
    stratified_b_cubed,
)


class Score(unittest.TestCase):
    truth = {"a": "O1", "b": "O1", "c": "O2"}

    def test_a_hidden_record_merged_with_its_own_person_scores_fully(self):
        got = score({"b": "a"}, self.truth, hidden={"a"})
        self.assertEqual((got["recall"], got["precision"]), (1.0, 1.0))

    def test_a_missed_pair_lowers_recall_and_a_wrong_pair_lowers_precision(self):
        self.assertEqual(score({}, self.truth, hidden={"a"})["recall"], 0.0)
        wrong = score({"b": "a", "c": "a"}, self.truth, hidden={"a"})
        # a, b, c merged: (a, b) is right, (a, c) is wrong, and (b, c) is not counted because neither is hidden.
        self.assertEqual((wrong["merged_pairs"], wrong["wrong_pairs"]), (2, 1))
        self.assertAlmostEqual(wrong["precision"], 0.5)

    def test_pairs_with_no_hidden_record_are_not_counted(self):
        self.assertEqual(score({"b": "a"}, self.truth, hidden=set())["merged_pairs"], 0)

    def test_analyze_merges_separates_dual_orcid_and_counts_snowballed_clusters(self):
        authors = [
            AuthorRecord(id="a1", name="Dual Author", orcid="O1", inst_ids={"I1"}, coauthors={"C1"}),
            AuthorRecord(id="a2", name="Dual Author", orcid="O2", inst_ids={"I1"}, coauthors={"C1"}),
            AuthorRecord(id="s1", name="Snow Author", orcid="S1"),
            AuthorRecord(id="s2", name="Snow Author", orcid="S2"),
            AuthorRecord(id="s3", name="Snow Author", orcid="S3"),
        ]
        truth = {"a1": "O1", "a2": "O2", "s1": "S1", "s2": "S2", "s3": "S3"}
        hidden = {"a2", "s2", "s3"}
        G = nx.Graph()
        G.add_edge("a1", "a2", weight=3.5, reasons=["name_match", "shared_inst", "shared_coauthors"])
        G.add_edge("s1", "s2", weight=2.2, reasons=["name_match", "shared_inst"])
        G.add_edge("s2", "s3", weight=2.2, reasons=["name_match", "shared_inst"])
        diag = analyze_merges({"a2": "a1", "s2": "s1", "s3": "s1"}, truth, hidden, authors, G)
        self.assertEqual(diag["likely_dual_orcid"], 1)
        self.assertEqual(diag["snowballed_clusters"], 1)
        self.assertEqual(diag["breakdown"]["direct_no_coauth_inst_emb"], 2)
        self.assertEqual(diag["breakdown"]["transitive_no_direct_edge"], 1)

    def test_b_cubed_ceaf_split_lump_and_stratified_slices(self):
        truth = {"a1": "O1", "a2": "O1", "b1": "O2", "b2": "O2", "c1": "O3"}
        # Exact recovery -> B3 = 1.0, CEAF = 1.0, split = 0.0, lump = 0.0
        perfect = {"a2": "a1", "b2": "b1"}
        self.assertEqual(b_cubed(perfect, truth)["f1"], 1.0)
        self.assertEqual(ceaf_metrics(perfect, truth)["f1"], 1.0)
        sl_perf = split_lump_metrics(perfect, truth)
        self.assertEqual((sl_perf["split_rate"], sl_perf["lump_rate"]), (0.0, 0.0))

        # Split O1 (unmerged) and lump O2 + O3 -> split_rate = 0.5, lump_rate = 1.0, B3 & CEAF strictly < 1
        imperfect = {"b2": "b1", "c1": "b1"}
        b3_imp = b_cubed(imperfect, truth)
        ceaf_imp = ceaf_metrics(imperfect, truth)
        sl_imp = split_lump_metrics(imperfect, truth)
        self.assertLess(b3_imp["precision"], 1.0)
        self.assertLess(b3_imp["recall"], 1.0)
        self.assertLess(ceaf_imp["f1"], 1.0)
        self.assertAlmostEqual(sl_imp["split_rate"], 0.5)
        self.assertAlmostEqual(sl_imp["lump_rate"], 1.0)

        # Stratified slices separate initials-only, full names, and career moves (disjoint inst_ids)
        authors = [
            AuthorRecord(id="a1", name="Alice Rarename", orcid="O1", inst_ids={"I_MIT"}),
            AuthorRecord(id="a2", name="A. Rarename", orcid=None, inst_ids={"I_ETH"}),  # career move + initials-only.
            AuthorRecord(id="b1", name="Bob Other", orcid="O2", inst_ids={"I_MIT"}),
            AuthorRecord(id="b2", name="Bob Other", orcid=None, inst_ids={"I_MIT"}),
            AuthorRecord(id="c1", name="Clara Solo", orcid=None, inst_ids={"I_OXF"}),
        ]
        slices = stratified_b_cubed(perfect, truth, hidden={"a2", "b2", "c1"}, authors=authors)
        self.assertEqual(slices["career_moves"]["n"], 1)
        self.assertEqual(slices["initials_only"]["n"], 1)
        self.assertEqual(slices["full_names"]["n"], 2)
        self.assertEqual(slices["career_moves"]["f1"], 1.0)


if __name__ == "__main__":
    unittest.main()
