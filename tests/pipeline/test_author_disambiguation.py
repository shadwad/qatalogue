import json
import unittest

import networkx as nx
import numpy as np

import _env
from pipeline.clients import orcid_client
from pipeline.core.author import AuthorRecord
from pipeline.core.disambiguation import (
    _is_two_syllable_initial_split,
    could_be_one_person,
    name_parts,
    names_match,
    names_match_with_inversion,
    orcid_names_compatible,
    same_name,
)
from pipeline.core.placeholders import is_consortium_name, is_placeholder_name
from pipeline.db.author_repo import build_author_records
from pipeline.db.connection import get_cache_connection, get_staging_connection
from pipeline.stages.pairwise_scoring import (
    _compute_corpus_stats,
    _full_name_records_compatible,
    _score_pair,
    apply_scored_merges,
    collect_pairwise_evidence,
    extract_pair_features,
    fit_fellegi_sunter_model,
    purge_swapped_orcids,
    rescue_anonymous_orcid_authors,
    run_two_pass_merges,
)


class ConsortiumAndPlaceholderTests(unittest.TestCase):
    def test_consortium_names_are_flagged_as_placeholders_without_touching_researchers(self):
        for name in (
            "Google Quantum AI",
            "Google AI Quantum",
            "Google Quantum AI and Collaborators",
            "Google AI Quantum and Collaborators",
            "ATLAS Collaboration",
            "LIGO Scientific Collaboration",
            "Members of the HRL Quantum Team and Collaborators",
            "Quantum Benchmark Consortium",
            "PsiQuantum team",
            "Microsoft Azure Quantum",
            "IBM Quantum",
            "AWS Center for Quantum Computing",
            "Quantum Hardware Team",
        ):
            self.assertTrue(is_consortium_name(name), name)
            self.assertTrue(is_placeholder_name(name), name)

        for real in (
            "Alice Carter",
            "Mikhail Ivanov",
            "Yu-Ming Chen",
            "Lukas Groß",
            "А. Б. Петров",
        ):
            self.assertFalse(is_consortium_name(real), real)
            self.assertFalse(is_placeholder_name(real), real)


class TransliterationAndNameMatchingTests(unittest.TestCase):
    def test_non_nfkd_latin_cyrillic_html_entities_and_unicode_hyphens(self):
        self.assertEqual(name_parts("Łukasz Sørensen"), ["lukasz", "sorensen"])
        self.assertEqual(name_parts("Lukas Groß"), ["lukas", "gross"])
        self.assertEqual(name_parts("Ólafur Sigurðsson"), ["olafur", "sigurdsson"])
        self.assertEqual(name_parts("Marco Dall&apos;Orto"), ["marco", "dallorto"])
        self.assertEqual(name_parts("Marco Dall’Orto"), ["marco", "dallorto"])
        self.assertEqual(name_parts("Wei‐Ming Chen"), ["weiming", "chen"])
        self.assertEqual(name_parts("Carlos J. Garcia Jr."), ["carlos", "j", "garcia"])
        self.assertEqual(name_parts("Иван Петрович Иванов"), ["ivan", "petrovich", "ivanov"])
        self.assertTrue(same_name("Иван Петрович Иванов", "I. P. Ivanov"))
        self.assertTrue(same_name("Lukas Groß", "Lukas Gross"))
        self.assertTrue(same_name("Max Schäfer", "Max Schaefer"))
        self.assertTrue(same_name("L. Obermüller", "L. Obermueller"))

    def test_homoglyphs_roman_surname_bibtex_braces_and_parentheticals(self):
        # Greek & Cyrillic homoglyph initials/letters preserve full token count and Latin letter.
        self.assertEqual(name_parts("Η. Weber"), ["h", "weber"])
        self.assertEqual(name_parts("F. Κ. Kostas"), ["f", "k", "kostas"])
        self.assertEqual(name_parts("Аnton I. Ivanov"), ["anton", "i", "ivanov"])
        self.assertEqual(name_parts("С. Jones"), ["c", "jones"])
        self.assertTrue(same_name("Η. Weber", "Hans Weber"))
        # 2-token surname "Iv" is preserved while 3-token Roman generational suffix & comma Jr. are stripped.
        self.assertEqual(name_parts("Michael Iv"), ["michael", "iv"])
        self.assertTrue(same_name("Michael Iv", "M. Iv"))
        self.assertEqual(name_parts("John Doe III"), ["john", "doe"])
        self.assertEqual(name_parts("John Smith, Jr."), ["john", "smith"])
        # BibTeX braces & misplaced combining marks do not shatter tokens.
        self.assertEqual(name_parts("Fr{é}d{é}ric Moreau"), ["frederic", "moreau"])
        self.assertEqual(
            name_parts("Henrik Testberg Sk{ae}r Examplesen"),
            ["henrik", "testberg", "skaer", "examplesen"],
        )
        self.assertEqual(name_parts("\u0301Angel Morales"), ["angel", "morales"])
        # Middle nickname parentheticals are ignored; trailing surname parentheticals remain compatible.
        self.assertEqual(name_parts("Mingwei (Jack) Zhou"), ["mingwei", "zhou"])
        self.assertEqual(name_parts("Wei (Nick) Lin"), ["wei", "lin"])
        self.assertTrue(same_name("Mingwei (Jack) Zhou", "Mingwei Zhou"))
        self.assertTrue(same_name("Mingwei (Jack) Zhou", "Mingwei W. Zhou"))
        self.assertEqual(name_parts("Priya Das(Gupta)"), ["priya", "das", "gupta"])
        self.assertEqual(name_parts("Priya Das (Gupta)"), ["priya", "das", "gupta"])
        self.assertTrue(names_match(name_parts("Priya Das(Gupta)"), name_parts("Priya Das (Gupta)")))
        self.assertTrue(names_match(name_parts("Priya Das(Gupta)"), name_parts("Priya Das")))

    def test_dotted_and_hyphenated_initials_and_mixed_middle_names(self):
        self.assertEqual(name_parts("Y.-M. Chen"), ["y", "m", "chen"])
        self.assertEqual(name_parts("M.L.W. Turner"), ["m", "l", "w", "turner"])
        self.assertEqual(name_parts("X-Y. Lin"), ["x", "y", "lin"])
        self.assertTrue(names_match(name_parts("Y.-M. Chen"), name_parts("Yuming Chen")))
        self.assertTrue(names_match(name_parts("S.-H. Wu"), name_parts("Sheng-Hsuan Wu")))
        self.assertTrue(names_match(name_parts("M.L.W. Turner"), name_parts("Michael L. W. Turner")))
        self.assertTrue(names_match(name_parts("Mike L. W. Turner"), name_parts("Michael L. W. Turner")))
        self.assertTrue(names_match(name_parts("T. Luis Vega"), name_parts("Tomas Luis Vega")))
        self.assertTrue(names_match(name_parts("M. Tariq Hasan"), name_parts("Muhammad Tariq Hasan")))
        self.assertTrue(names_match(name_parts("H. Minh Tran"), name_parts("Hai-Minh Tran")))
        self.assertTrue(names_match(name_parts("K. Kellerman Examplesen"), name_parts("Kristian K. Examplesen")))
        self.assertTrue(names_match(name_parts("Joe Carter"), name_parts("Joseph J. Carter")))

        # Distinct given names & conflicting middle initials stay separate.
        self.assertFalse(could_be_one_person(["zhiyuan"], ["zhiyan"]))
        self.assertFalse(could_be_one_person(["j", "m"], ["j", "r"]))
        self.assertFalse(names_match(name_parts("Zhiyuan Wang"), name_parts("Zhiyan Wang")))
        # Two single-letter initials must never trigger false two-syllable splits on single-token given names such as James.
        for bad_given in ("james", "jeffrey", "joseph", "jensen", "jerome"):
            self.assertFalse(_is_two_syllable_initial_split(bad_given, "j", "e"), f"J. E. falsely split {bad_given}")
            self.assertFalse(could_be_one_person(["j", "e", "k"], [bad_given, "k"]), f"J. E. K. falsely matched {bad_given} K.")
        # Valid two-syllable romanized Chinese/Korean splits match cleanly even with trailing middle initials, while preserving C. H. <-> Charles.
        self.assertTrue(_is_two_syllable_initial_split("yuming", "y", "m"))
        self.assertTrue(_is_two_syllable_initial_split("shenghsuan", "s", "h"))
        self.assertTrue(_is_two_syllable_initial_split("joonho", "j", "h"))
        self.assertTrue(_is_two_syllable_initial_split("guoping", "g", "p"))
        self.assertTrue(could_be_one_person(["y", "m", "k"], ["yuming", "k"]))
        self.assertTrue(could_be_one_person(["c", "h"], ["charles"]))
        # Space-less middle parenthetical nickname stripped cleanly while preserving trailing surname parenthetical.
        self.assertEqual(name_parts("Mingwei(Jack) Zhou"), ["mingwei", "zhou"])
        self.assertEqual(name_parts("Priya Das(Gupta)"), ["priya", "das", "gupta"])
        # Length-aware Damerau-Levenshtein handles 1-char edits on >=7 char surnames without conflating Miller/Muller.
        self.assertTrue(same_name("Jan Kowalski", "Jan Kowalska"))
        self.assertTrue(same_name("Anders Sorensen", "Anders Sorenson"))
        self.assertFalse(same_name("John Miller", "John Muller"))
        self.assertFalse(same_name("Paul Walker", "Paul Walter"))

    def test_name_inversion_and_compound_surnames_without_false_rotations(self):
        self.assertTrue(names_match_with_inversion(name_parts("Ádám Kovács"), name_parts("Kovacs Adam")))
        self.assertTrue(names_match_with_inversion(name_parts("Fang Zhang"), name_parts("Zhang Fang")))
        self.assertTrue(names_match_with_inversion(name_parts("Wei‐Min Zhao"), name_parts("Zhao Wei-Min")))
        self.assertTrue(names_match(name_parts("Elena Morales"), name_parts("Elena Morales Vega")))
        self.assertTrue(names_match(name_parts("Clara Ruiz-Blanco"), name_parts("C. Blanco")))
        # Must not rotate when both records already share the same surname, or drop middle tokens.
        self.assertFalse(names_match_with_inversion(name_parts("A.–M. S. Laurent"), name_parts("Maxime A. Laurent")))
        self.assertFalse(names_match_with_inversion(name_parts("Chen Ming Wei"), name_parts("Wei Chen")))

    def test_orcid_name_compatibility_guard_blocks_conflicting_assignments_but_allows_surname_changes(self):
        self.assertTrue(orcid_names_compatible("Milena Novaković", "Milena Petrović"))
        self.assertTrue(orcid_names_compatible("Freja T. Lindholm", "Freja T. Sørensen"))
        self.assertTrue(orcid_names_compatible("Clara Ruiz-Blanco", "C. Blanco"))
        self.assertTrue(orcid_names_compatible("Max Schäfer", "Max Schaefer"))
        self.assertTrue(orcid_names_compatible("Taro Yamada", "太郎 山田"))
        self.assertTrue(orcid_names_compatible("Jan Płoński", "Janek Płoński"))
        self.assertTrue(orcid_names_compatible("Jiaohao Lin", "Jiahao Lin"))
        self.assertTrue(orcid_names_compatible("J. E. Jordan", "Elena Jordan"))
        # Conflicting coauthor ORCID assignments must be rejected.
        self.assertFalse(orcid_names_compatible("Wei Chen", "Min Zhou"))
        self.assertFalse(orcid_names_compatible("Arthur C. Grant", "David Park"))
        self.assertFalse(orcid_names_compatible("Robert W. Foster", "Stephen J. Baker"))


class BlockingCanonicalAndTwoPassTests(unittest.TestCase):
    def test_canonical_id_never_picks_synthetic_noid_over_real_openalex_id(self):
        authors = [
            AuthorRecord(id="NO_ID_W123_0", name="Tomas Luis Vega", orcid="0000-0001-1111-1111", paper_ids={"p1", "p2", "p3"}),
            AuthorRecord(id="A5001234567", name="T. Luis Vega", paper_ids={"p4"}),
        ]
        G = nx.Graph()
        G.add_edge("NO_ID_W123_0", "A5001234567", weight=3.5, reasons=["name_match", "shared_inst", "shared_coauthors"])
        merges, refused = apply_scored_merges(G, authors, audit=False)
        self.assertEqual(merges, {"NO_ID_W123_0": "A5001234567"})
        self.assertEqual(sum(refused.values()), 0)

    def test_multi_key_blocking_connects_inversions_umlauts_compound_surnames_and_safe_orcids(self):
        authors = [
            # Inverted name pair
            AuthorRecord(id="A1", name="Ádám Kovács", inst_ids={"I1"}, coauthors={"C1"}, paper_ids={"p1"}),
            AuthorRecord(id="A2", name="Kovacs Adam", inst_ids={"I1"}, coauthors={"C1"}, paper_ids={"p2"}),
            # German umlaut pair
            AuthorRecord(id="A3", name="Lukas Obermüller", inst_ids={"I2"}, coauthors={"C2"}, paper_ids={"p3"}),
            AuthorRecord(id="A4", name="L. Obermueller", inst_ids={"I2"}, coauthors={"C2"}, paper_ids={"p4"}),
            # Compound surname pair
            AuthorRecord(id="A5", name="Elena Morales", inst_ids={"I3"}, coauthors={"C3"}, paper_ids={"p5"}),
            AuthorRecord(id="A6", name="Elena Morales Vega", inst_ids={"I3"}, coauthors={"C3"}, paper_ids={"p6"}),
            # Same-ORCID marriage surname change (allowed)
            AuthorRecord(id="A7", name="Milena Novaković", orcid="0000-0001-0000-0105", paper_ids={"p7"}),
            AuthorRecord(id="A8", name="Milena Petrović", orcid="0000-0001-0000-0105", paper_ids={"p8"}),
            # Conflicting coauthor shared ORCID (blocked)
            AuthorRecord(id="A9", name="Wei Chen", orcid="0000-0001-0000-0106", inst_ids={"I4"}, coauthors={"C4"}, paper_ids={"p9"}),
            AuthorRecord(id="A10", name="Min Zhou", orcid="0000-0001-0000-0106", inst_ids={"I4"}, coauthors={"C4"}, paper_ids={"p10"}),
        ]
        G = collect_pairwise_evidence(authors)
        merges, _ = apply_scored_merges(G, authors, audit=False)
        self.assertEqual(merges.get("A2"), "A1")
        self.assertEqual(merges.get("A4"), "A3")
        self.assertIn("A5", {merges.get("A6"), "A5"} if "A6" in merges else set())
        self.assertTrue(merges.get("A8") == "A7" or merges.get("A7") == "A8")
        self.assertNotIn("A9", merges)
        self.assertNotIn("A10", merges)

    def test_two_pass_merge_uses_newly_merged_coauthors_in_pass_2(self):
        # Pass 1 merges coauthor B2 -> B1 (shared inst + high embedding).
        # Pass 2 then sees that A1 (coauthor B1) and A2 (coauthor B2 -> B1) now share coauthor B1.
        v = np.array([1.0, 0.0, 0.0], dtype=np.float32)
        authors = [
            AuthorRecord(id="B1", name="Bob Smith", inst_ids={"I1"}, embedding=v, paper_ids={"p1"}),
            AuthorRecord(id="B2", name="B. Smith", inst_ids={"I1"}, embedding=v, paper_ids={"p2"}),
            AuthorRecord(id="A1", name="Alice Chen", coauthors={"B1"}, paper_ids={"p1"}),
            AuthorRecord(id="A2", name="A. Chen", coauthors={"B2"}, paper_ids={"p2"}),
        ]
        G1 = collect_pairwise_evidence(authors)
        merges1, _ = apply_scored_merges(G1, authors, audit=False)
        # In pass 1, A1 and A2 share neither inst nor coauthor -> unmerged.
        self.assertNotIn("A2", merges1)
        merges2, _, _ = run_two_pass_merges(authors, audit=False)
        self.assertEqual(merges2.get("B2"), "B1")
        self.assertEqual(merges2.get("A2"), "A1")

    def test_rescue_anonymous_orcid_authors_from_raw_name_peer_and_orcid_cache(self):
        _env.fresh_staging()
        with get_staging_connection() as conn:
            conn.executemany(
                "INSERT INTO authors (author_id, name, orcid) VALUES (?, ?, ?)",
                [
                    ("A_RAW", "Anonymous", "0000-0001-0000-0001"),
                    ("A_PEER_ANON", "Anonymous", "0000-0001-0000-0002"),
                    ("A_PEER_REAL", "David Miller", "0000-0001-0000-0002"),
                    ("A_CACHE", "Anonymous", "0000-0001-0000-0003"),
                    ("A_CONSORT", "Google Quantum AI", "0000-0001-0000-0004"),
                ],
            )
            conn.executemany(
                "INSERT INTO authorships (paper_id, author_id, openalex_author_id, raw_author_name) VALUES (?, ?, ?, ?)",
                [
                    ("p1", "A_RAW", "A_RAW", "Nora Patel"),
                    ("p2", "A_PEER_ANON", "A_PEER_ANON", None),
                    ("p3", "A_PEER_REAL", "A_PEER_REAL", None),
                    ("p4", "A_CACHE", "A_CACHE", None),
                ],
            )
            conn.commit()
        with get_cache_connection() as cconn:
            cconn.execute("CREATE TABLE IF NOT EXISTS api_cache (url TEXT PRIMARY KEY, response TEXT)")
            cconn.execute(
                "INSERT OR REPLACE INTO api_cache (url, response) VALUES (?, ?)",
                (
                    f"{orcid_client.ORCID_API_BASE}/0000-0001-0000-0003/person",
                    json.dumps({"name": {"credit-name": {"value": "Martin Keller"}}}),
                ),
            )
            cconn.commit()

        n = rescue_anonymous_orcid_authors()
        self.assertEqual(n, 3)
        with get_staging_connection() as conn:
            got = dict(conn.execute("SELECT author_id, name FROM authors").fetchall())
        self.assertEqual(got["A_RAW"], "Nora Patel")
        self.assertEqual(got["A_PEER_ANON"], "David Miller")
        self.assertEqual(got["A_CACHE"], "Martin Keller")
        self.assertEqual(got["A_CONSORT"], "Google Quantum AI")

    def test_score_pair_refuses_consortium_even_with_matching_name_and_inst(self):
        a1 = AuthorRecord(id="A1", name="Google Quantum AI", inst_ids={"I1"}, coauthors={"C1"})
        a2 = AuthorRecord(id="A2", name="Google Quantum AI", inst_ids={"I1"}, coauthors={"C1"})
        self.assertIsNone(_score_pair(a1, a2))

    def test_purge_swapped_orcids_and_orcid_latin_name_flow_into_author_records(self):
        _env.fresh_staging()
        with get_staging_connection() as conn:
            conn.executemany(
                "INSERT INTO authors (author_id, name, orcid, orcid_latin_name) VALUES (?, ?, ?, ?)",
                [
                    ("A_OWNER", "Arthur C. Grant", "0000-0001-0000-0101", None),
                    ("A_OTHER", "David Park", "0000-0001-0000-0101", None),
                    ("A_MAJ", "Lukas Weber", "0000-0001-0000-0102", None),
                    ("A_MIN", "Victor Novak", "0000-0001-0000-0102", None),
                    ("A_TIE1", "Claire Lin", "0000-0001-0000-0103", None),
                    ("A_TIE2", "Yuchen Lin", "0000-0001-0000-0103", None),
                    ("A_NICK1", "Darius Karimi", "0000-0001-0000-0104", None),
                    ("A_NICK2", "Farid Karimi", "0000-0001-0000-0104", None),
                    ("A_INIT", "K. Weber", "0000-0001-9999-0001", "Klaus Weber"),
                ],
            )
            papers = [("P_OWNER",), ("P_OTHER",), ("P_MIN",), ("P_TIE1",), ("P_TIE2",), ("P_NICK2",), ("P_INIT",)]
            papers += [(f"P_MAJ_{k}",) for k in range(6)] + [(f"P_NICK1_{k}",) for k in range(5)]
            conn.executemany(
                "INSERT INTO papers (paper_id, title, year, venue_id, venue_name) VALUES (?, 'T', 2024, 'V1', 'PRX Quantum')",
                papers,
            )
            auths = [
                ("P_OWNER", "A_OWNER"), ("P_OTHER", "A_OTHER"), ("P_MIN", "A_MIN"),
                ("P_TIE1", "A_TIE1"), ("P_TIE2", "A_TIE2"), ("P_NICK2", "A_NICK2"), ("P_INIT", "A_INIT"),
            ] + [(f"P_MAJ_{k}", "A_MAJ") for k in range(6)] + [(f"P_NICK1_{k}", "A_NICK1") for k in range(5)]
            conn.executemany("INSERT INTO authorships (paper_id, author_id) VALUES (?, ?)", auths)
            conn.execute(
                "INSERT INTO paper_text (paper_id, referenced_works) VALUES ('P_INIT', ?)",
                (json.dumps(["https://openalex.org/W111", "W222"]),),
            )
            conn.commit()

        with get_cache_connection() as cconn:
            cconn.execute("CREATE TABLE IF NOT EXISTS api_cache (url TEXT PRIMARY KEY, response TEXT)")
            cconn.execute(
                "INSERT OR REPLACE INTO api_cache (url, response) VALUES (?, ?)",
                (
                    f"{orcid_client.ORCID_API_BASE}/0000-0001-0000-0101/person",
                    json.dumps({"name": {"given-names": {"value": "Arthur C."}, "family-name": {"value": "Grant"}}}),
                ),
            )
            cconn.commit()

        cleared = purge_swapped_orcids()
        self.assertEqual(cleared, 2)
        recs = {r.id: r for r in build_author_records(use_canonical=False)}
        self.assertEqual(recs["A_OWNER"].orcid, "0000-0001-0000-0101")
        self.assertIsNone(recs["A_OTHER"].orcid)
        self.assertEqual(recs["A_MAJ"].orcid, "0000-0001-0000-0102")
        self.assertIsNone(recs["A_MIN"].orcid)
        # 1-vs-1 tie and rare same-surname variant without cached /person stay intact.
        self.assertEqual(recs["A_TIE1"].orcid, "0000-0001-0000-0103")
        self.assertEqual(recs["A_TIE2"].orcid, "0000-0001-0000-0103")
        self.assertEqual(recs["A_NICK2"].orcid, "0000-0001-0000-0104")
        # Initials-only author expanded via orcid_latin_name + referenced_works loaded.
        self.assertEqual(recs["A_INIT"].name_parts, ["klaus", "weber"])
        self.assertEqual(recs["A_INIT"].referenced_works, {"W111", "W222"})

    def test_common_surname_relational_guard_and_bibliographic_coupling(self):
        # Build a >=55-author corpus so corpus calibration activates on mega-surname "Wang".
        v = np.array([1.0, 0.0, 0.0], dtype=np.float32)
        filler = [
            AuthorRecord(id=f"F{i}", name=f"Person{i} Wang", inst_ids={"I_MEGA"}, paper_ids={f"pf{i}"})
            for i in range(55)
        ]
        # Give I_MEGA high df (>800 simulated? No, best_inst_df=57<=150 if only 57; add 200 to I_MEGA so df > 150).
        filler += [
            AuthorRecord(id=f"M{i}", name=f"Other{i} Smith", inst_ids={"I_MEGA"}, paper_ids={f"pm{i}"})
            for i in range(160)
        ]
        w1 = AuthorRecord(
            id="W1", name="Wei Wang", inst_ids={"I_MEGA"}, subtopics={"T1/S1"},
            embedding=v, paper_ids={"p1"},
        )
        w2 = AuthorRecord(
            id="W2", name="Wei Wang", inst_ids={"I_MEGA"}, subtopics={"T1/S1"},
            embedding=np.array([0.88, 0.475, 0.0], dtype=np.float32), paper_ids={"p2"},
        )
        stats = _compute_corpus_stats([w1, w2, *filler])
        cand_no_rel = _score_pair(w1, w2, stats=stats)
        self.assertIsNotNone(cand_no_rel)
        self.assertLess(cand_no_rel.score, 2.0)
        self.assertIn("capped_common_name_no_relational", cand_no_rel.reasons)

        # Adding direct self-citation (w2 cites w1's paper p1) unlocks the merge cleanly.
        w2_self = AuthorRecord(
            id="W2", name="Wei Wang", inst_ids={"I_MEGA"}, subtopics={"T1/S1"},
            embedding=w2.embedding, paper_ids={"p2"}, referenced_works={"p1"},
        )
        cand_self = _score_pair(w1, w2_self, stats=stats)
        self.assertIsNotNone(cand_self)
        self.assertGreaterEqual(cand_self.score, 2.0)
        self.assertIn("self_citation", cand_self.reasons)

        # Rare bibliographic coupling (>=2 refs with df <= 10) also unlocks the merge.
        w1_bib = AuthorRecord(
            id="W1", name="Wei Wang", inst_ids={"I_MEGA"}, subtopics={"T1/S1"},
            embedding=v, paper_ids={"p1"}, referenced_works={"R_NICHE_1", "R_NICHE_2"},
        )
        w2_bib = AuthorRecord(
            id="W2", name="Wei Wang", inst_ids={"I_MEGA"}, subtopics={"T1/S1"},
            embedding=w2.embedding, paper_ids={"p2"}, referenced_works={"R_NICHE_1", "R_NICHE_2"},
        )
        stats_bib = _compute_corpus_stats([w1_bib, w2_bib, *filler])
        cand_bib = _score_pair(w1_bib, w2_bib, stats=stats_bib)
        self.assertIsNotNone(cand_bib)
        self.assertGreaterEqual(cand_bib.score, 2.0)
        self.assertIn("bib_coupling", cand_bib.reasons)

    def test_cluster_linkage_guards_block_initials_bridge_centroid_drift_and_strict_orcid_override(self):
        # 1. Initials-only bridge refused when full-name clusters lack a direct >=2.0 edge.
        a1 = AuthorRecord(id="A1", name="Joonho Lee", paper_ids={"p1"})
        a2 = AuthorRecord(id="A2", name="Joon-Ho Lee", paper_ids={"p2"})
        a_init = AuthorRecord(id="A3", name="J. Lee", paper_ids={"p3"})
        G_init = nx.Graph()
        G_init.add_edge("A1", "A3", weight=3.0, reasons=["name_match", "shared_inst"])
        G_init.add_edge("A3", "A2", weight=2.5, reasons=["name_match", "shared_inst"])
        merges_init, ref_init = apply_scored_merges(G_init, [a1, a2, a_init], audit=False)
        self.assertEqual(merges_init, {"A3": "A1"})
        self.assertEqual(ref_init["initials bridge"], 1)

        # 2. Cluster centroid drift refused when >=2-member cluster merges low-cosine record without coauthor/ORCID.
        c1 = AuthorRecord(id="C1", name="Alice Mueller", embedding=np.array([1.0, 0.0], dtype=np.float32), paper_ids={"p1"})
        c2 = AuthorRecord(id="C2", name="Alice Mueller", embedding=np.array([0.99, 0.14], dtype=np.float32), paper_ids={"p2"})
        c3 = AuthorRecord(id="C3", name="Alice Mueller", embedding=np.array([0.0, 1.0], dtype=np.float32), paper_ids={"p3"})
        G_drift = nx.Graph()
        G_drift.add_edge("C1", "C2", weight=3.0, reasons=["name_match", "shared_inst"])
        G_drift.add_edge("C2", "C3", weight=2.2, reasons=["name_match", "shared_inst"])
        merges_drift, ref_drift = apply_scored_merges(G_drift, [c1, c2, c3], audit=False)
        self.assertEqual(merges_drift, {"C2": "C1"})
        self.assertEqual(ref_drift["low cluster centroid sim"], 1)

        # 3. Single-edge multi-cluster bridge refused without >=2 cross-edges or >=2 coauthors.
        m1 = AuthorRecord(id="M1", name="Bob Klein", paper_ids={"p1"})
        m2 = AuthorRecord(id="M2", name="Bob Klein", paper_ids={"p2"})
        m3 = AuthorRecord(id="M3", name="Bob Klein", paper_ids={"p3"})
        m4 = AuthorRecord(id="M4", name="Bob Klein", paper_ids={"p4"})
        G_br = nx.Graph()
        G_br.add_edge("M1", "M2", weight=3.5, reasons=["name_match", "shared_inst", "shared_coauthors"])
        G_br.add_edge("M3", "M4", weight=3.5, reasons=["name_match", "shared_inst", "shared_coauthors"])
        G_br.add_edge("M2", "M3", weight=2.1, reasons=["name_match", "shared_inst"])
        merges_br, ref_br = apply_scored_merges(G_br, [m1, m2, m3, m4], audit=False)
        self.assertEqual(ref_br["single-edge cluster bridge"], 1)
        self.assertNotEqual(merges_br.get("M3", "M3"), merges_br.get("M1", "M1"))

        # 4. Stricter different-ORCID override: 1 shared coauthor refused; 2 coauthors or cached /works overlap allowed.
        d1 = AuthorRecord(id="D1", name="Daniel Brooks", orcid="0000-0001-0000-0011", coauthors={"X1"}, paper_ids={"p1"})
        d2 = AuthorRecord(id="D2", name="Daniel Brooks", orcid="0000-0001-0000-0012", coauthors={"X1"}, paper_ids={"p2"})
        G_d = nx.Graph()
        G_d.add_edge("D1", "D2", weight=4.0, reasons=["name_match", "shared_inst", "shared_coauthors"])
        merges_d1, ref_d1 = apply_scored_merges(G_d, [d1, d2], audit=False)
        self.assertEqual(merges_d1, {})
        self.assertEqual(ref_d1["different ORCIDs"], 1)

        # With cached ORCID /works DOI overlap, distinct ORCIDs for same person are allowed.
        with get_cache_connection() as cconn:
            cconn.execute("CREATE TABLE IF NOT EXISTS api_cache (url TEXT PRIMARY KEY, response TEXT)")
            works_payload = json.dumps({
                "group": [{"work-summary": [{"external-ids": {"external-id": [{"external-id-type": "doi", "external-id-value": "10.1103/prxquantum.5.010301"}]}}]}]
            })
            cconn.executemany(
                "INSERT OR REPLACE INTO api_cache (url, response) VALUES (?, ?)",
                [
                    (f"{orcid_client.ORCID_API_BASE}/0000-0001-0000-0011/works", works_payload),
                    (f"{orcid_client.ORCID_API_BASE}/0000-0001-0000-0012/works", works_payload),
                ],
            )
            cconn.commit()
        merges_dw, ref_dw = apply_scored_merges(G_d, [d1, d2], audit=False)
        self.assertEqual(merges_dw, {"D2": "D1"})
        self.assertEqual(ref_dw["different ORCIDs"], 0)

    def test_same_paper_orcid_collision_purging(self):
        _env.fresh_staging()
        with get_staging_connection() as conn:
            conn.executemany(
                "INSERT INTO authors (author_id, name, orcid) VALUES (?, ?, ?)",
                [
                    # 1. Same-paper same-surname conflict (uncached): Shi-Hai Chen (3 papers) vs Qian Chen (1 paper) -> clear Qian.
                    ("A_CHEN_1", "Shi-Hai Chen", "0000-0001-0000-0201"),
                    ("A_CHEN_2", "Qian Chen", "0000-0001-0000-0201"),
                    # 2. Same-paper 1-vs-1 tie: real OA id vs synthetic NO_ID_* (uncached) -> clear NO_ID_*.
                    ("A_RUIZ", "M. Ruiz", "0000-0001-0000-0202"),
                    ("NO_ID_P2_3", "Carlos Navarro-Vega", "0000-0001-0000-0202"),
                    # 3. Same-paper 3-author group: compatible pair (H. Lin, Hong Lin) + incompatible H. Haddad -> clear H. Haddad.
                    ("A_HLIN1", "H. Lin", "0000-0001-0000-0203"),
                    ("A_HLIN2", "Hong Lin", "0000-0001-0000-0203"),
                    ("A_HADDAD", "H. Haddad", "0000-0001-0000-0203"),
                    # 4. Same-paper 1-vs-1 tie between two real OA ids (uncached) -> leave untouched.
                    ("A_REAL1", "Elena Sokolova", "0000-0001-0000-0204"),
                    ("A_REAL2", "Priya Nair", "0000-0001-0000-0204"),
                ],
            )
            papers = [("P1",), ("P1b",), ("P1c",), ("P2",), ("P3",), ("P4",)]
            conn.executemany(
                "INSERT INTO papers (paper_id, title, year, venue_id, venue_name) VALUES (?, 'T', 2024, 'V1', 'PRX Quantum')",
                papers,
            )
            conn.executemany(
                "INSERT INTO authorships (paper_id, author_id) VALUES (?, ?)",
                [
                    ("P1", "A_CHEN_1"), ("P1b", "A_CHEN_1"), ("P1c", "A_CHEN_1"), ("P1", "A_CHEN_2"),
                    ("P2", "A_RUIZ"), ("P2", "NO_ID_P2_3"),
                    ("P3", "A_HLIN1"), ("P3", "A_HLIN2"), ("P3", "A_HADDAD"),
                    ("P4", "A_REAL1"), ("P4", "A_REAL2"),
                ],
            )
            conn.commit()

        cleared = purge_swapped_orcids()
        self.assertEqual(cleared, 3)
        with get_staging_connection() as conn:
            cleared_ids = {r[0] for r in conn.execute("SELECT author_id FROM cleared_orcids")}
        self.assertEqual(cleared_ids, {"A_CHEN_2", "NO_ID_P2_3", "A_HADDAD"})

    def test_build_time_email_grant_orcid_works_and_employment_signals(self):
        _env.fresh_staging()
        with get_cache_connection() as cconn:
            cconn.execute("CREATE TABLE IF NOT EXISTS api_cache (url TEXT PRIMARY KEY, response TEXT)")
            cconn.execute("DELETE FROM api_cache")
            # Cached ORCID /record for O_WORKS (lists DOI & arXiv work) and O_EMP (lists ETH Zurich employment ROR).
            rec_works = {
                "person": {"name": {"given-names": {"value": "Alice"}, "family-name": {"value": "Chen"}}},
                "activities-summary": {
                    "works": {
                        "group": [{
                            "work-summary": [{
                                "external-ids": {
                                    "external-id": [
                                        {"external-id-type": "doi", "external-id-value": "10.1103/prxquantum.5.010399"},
                                        {"external-id-type": "arxiv", "external-id-value": "2401.12345"},
                                    ]
                                }
                            }]
                        }]
                    }
                },
            }
            rec_emp = {
                "person": {"name": {"given-names": {"value": "Lukas"}, "family-name": {"value": "Bauer"}}},
                "activities-summary": {
                    "employments": {
                        "affiliation-group": [{
                            "summaries": [{
                                "employment-summary": {
                                    "organization": {
                                        "name": "ETH Zurich",
                                        "disambiguated-organization": {
                                            "disambiguation-source": "ROR",
                                            "disambiguated-organization-identifier": "https://ror.org/05a28rw58",
                                        },
                                    }
                                }
                            }]
                        }]
                    }
                },
            }
            cconn.executemany(
                "INSERT OR REPLACE INTO api_cache (url, response) VALUES (?, ?)",
                [
                    (f"{orcid_client.ORCID_API_BASE}/0000-0001-5555-0001/record", json.dumps(rec_works)),
                    (f"{orcid_client.ORCID_API_BASE}/0000-0001-5555-0002/record", json.dumps(rec_emp)),
                ],
            )
            cconn.commit()

        with get_staging_connection() as conn:
            conn.executemany(
                "INSERT INTO institutions (inst_id, ror, display_name, location_code) VALUES (?, ?, ?, ?)",
                [
                    ("I_ETH", "05a28rw58", "ETH Zurich", "CH"),
                    ("I_MIT", "042nb2s44", "MIT", "US"),
                    ("I_OXF", "052gg0110", "University of Oxford", "GB"),
                ],
            )
            conn.executemany(
                "INSERT INTO authors (author_id, name, orcid) VALUES (?, ?, ?)",
                [
                    # 1. Surname change linked by personal email (and zero email PII in reasons/audit).
                    ("A_EM1", "Milena Novaković", None),
                    ("A_EM2", "Milena Petrović", None),
                    # 2. Incompatible names sharing an email -> must not merge.
                    ("A_EM_BAD1", "Alicia Y. Mercer", None),
                    ("A_EM_BAD2", "Andrew N. Mercer", None),
                    # 3. Role mailbox & same-paper leaked email -> must be filtered out.
                    ("A_ROLE1", "Chris Taylor", None),
                    ("A_ROLE2", "Chris Taylor", None),
                    ("A_LEAK1", "Sam Patel", None),
                    ("A_LEAK2", "Sam Patel", None),
                    # 4. Career-move grant overlap (same rare award_id across two different institutions)
                    ("A_GR1", "Marek Nowak", None),
                    ("A_GR2", "Marek Nowak", None),
                    # 5. ORCID /works reverse-linking (DOI + arXiv) to ORCID-less author
                    ("A_OW_OWNER", "Alice Chen", "0000-0001-5555-0001"),
                    ("A_OW_DOI", "A. Chen", None),
                    ("A_OW_AX", "Alice Chen", None),
                    # 6. ORCID /employments ROR corroboration (no shared staging inst_id, shares employment ROR + subtopic)
                    ("A_EMP_OWNER", "Lukas Bauer", "0000-0001-5555-0002"),
                    ("A_EMP_PAST", "Lukas Bauer", None),
                ],
            )
            conn.executemany(
                "INSERT INTO papers (paper_id, title, year, venue_id, venue_name, doi) VALUES (?, 'T', 2024, 'V1', 'PRX Quantum', ?)",
                [
                    ("P_EM1", None), ("P_EM2", None),
                    ("P_EB1", None), ("P_EB2", None),
                    ("P_R1", None), ("P_R2", None),
                    ("P_LK1", None), ("P_LK2", None),
                    ("P_GR1", None), ("P_GR2", None),
                    ("P_OW1", "10.1103/prxquantum.5.010301"),
                    ("P_OW2", "10.1103/prxquantum.5.010399"),
                    ("P_OW3", None),
                    ("P_EMP1", None), ("P_EMP2", None),
                ],
            )
            conn.executemany(
                "INSERT INTO authorships (paper_id, author_id, openalex_institution_id, raw_affiliation_string) VALUES (?, ?, ?, ?)",
                [
                    ("P_EM1", "A_EM1", "I_MIT", "MIT, USA. milena@example.edu"),
                    ("P_EM2", "A_EM2", "I_OXF", "Oxford, UK. milena@example.edu"),
                    ("P_EB1", "A_EM_BAD1", "I_MIT", "MIT, USA. mercer@example.edu"),
                    ("P_EB2", "A_EM_BAD2", "I_MIT", "MIT, USA. mercer@example.edu"),
                    ("P_R1", "A_ROLE1", "I_MIT", "Quantum Group, MIT. quantum@example.edu"),
                    ("P_R2", "A_ROLE2", "I_OXF", "Quantum Group, Oxford. quantum@example.edu"),
                    # Same email placed onto two coauthors on P_LK1 -> dropped.
                    ("P_LK1", "A_LEAK1", "I_MIT", "MIT, USA. shared.corresp@example.edu"),
                    ("P_LK1", "A_LEAK2", "I_MIT", "MIT, USA. shared.corresp@example.edu"),
                    ("P_LK2", "A_LEAK2", "I_OXF", "Oxford, UK. shared.corresp@example.edu"),
                    # Rare grant across different institutions
                    ("P_GR1", "A_GR1", "I_MIT", "MIT, USA"),
                    ("P_GR2", "A_GR2", "I_OXF", "Oxford, UK"),
                    # ORCID /works reverse-link
                    ("P_OW1", "A_OW_OWNER", "I_MIT", "MIT, USA"),
                    ("P_OW2", "A_OW_DOI", "I_OXF", "Oxford, UK"),
                    ("P_OW3", "A_OW_AX", "I_ETH", "ETH Zurich, CH"),
                    # ORCID /employments corroboration (owner at MIT, past paper at ETH Zurich)
                    ("P_EMP1", "A_EMP_OWNER", "I_MIT", "MIT, USA"),
                    ("P_EMP2", "A_EMP_PAST", "I_ETH", "ETH Zurich, CH"),
                ],
            )
            conn.executemany(
                "INSERT INTO paper_text (paper_id, grants, arxiv_id) VALUES (?, ?, ?)",
                [
                    ("P_GR1", json.dumps([["NSF", "PHY-2045678"]]), None),
                    ("P_GR2", json.dumps([["NSF", "PHY 2045678"]]), None),
                    ("P_OW3", None, "2401.12345v2"),
                ],
            )
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS paper_subtopics (paper_id TEXT, topic_id TEXT, subtopic_id TEXT, confidence REAL, rank INTEGER);
                INSERT INTO paper_subtopics VALUES
                    ('P_GR1', 't1', 's1', 0.9, 0), ('P_GR2', 't1', 's1', 0.9, 0),
                    ('P_EMP1', 't1', 's1', 0.9, 0), ('P_EMP2', 't1', 's1', 0.9, 0);
            """)
            conn.commit()

        authors = build_author_records(use_canonical=False)
        by_id = {a.id: a for a in authors}
        # Role mailbox and same-paper leaked email must be stripped; personal email retained.
        self.assertEqual(by_id["A_EM1"].emails, {"milena@example.edu"})
        self.assertEqual(by_id["A_ROLE1"].emails, set())
        self.assertEqual(by_id["A_LEAK1"].emails, set())
        self.assertEqual(by_id["A_GR1"].grants, {"PHY2045678"})
        self.assertEqual(by_id["A_GR2"].grants, {"PHY2045678"})
        self.assertEqual(by_id["A_EMP_OWNER"].employment_rors, {"05a28rw58"})
        self.assertEqual(by_id["A_EMP_PAST"].inst_rors, {"05a28rw58"})
        self.assertEqual(by_id["A_OW_AX"].paper_arxiv_ids, {"2401.12345"})

        # Give Marek Nowak high embedding sim so name (1.0) + grant (0.65) + subtopic (0.30) + emb (0.20) crosses 2.0.
        v = np.array([1.0, 0.0, 0.0], dtype=np.float32)
        by_id["A_GR1"].embedding = v
        by_id["A_GR2"].embedding = v

        G = collect_pairwise_evidence(authors)
        # Zero raw email strings anywhere in edge reasons.
        for _u, _v, d in G.edges(data=True):
            self.assertNotIn("@", " ".join(d.get("reasons") or ()))

        self.assertIn("shared_email", G["A_EM1"]["A_EM2"]["reasons"])
        self.assertFalse(G.has_edge("A_EM_BAD1", "A_EM_BAD2"))
        self.assertIn("shared_grant", G["A_GR1"]["A_GR2"]["reasons"])
        self.assertIn("orcid_works_verified", G["A_OW_OWNER"]["A_OW_DOI"]["reasons"])
        self.assertIn("orcid_works_verified", G["A_OW_OWNER"]["A_OW_AX"]["reasons"])
        self.assertIn("orcid_employment", G["A_EMP_OWNER"]["A_EMP_PAST"]["reasons"])

        merges, _ = apply_scored_merges(G, authors, audit=False)
        self.assertEqual(merges.get("A_EM2"), "A_EM1")
        self.assertNotIn("A_EM_BAD2", merges)
        self.assertNotIn("A_ROLE2", merges)
        self.assertNotIn("A_LEAK2", merges)
        self.assertEqual(merges.get("A_GR2"), "A_GR1")
        self.assertEqual(merges.get("A_OW_DOI"), "A_OW_OWNER")
        self.assertEqual(merges.get("A_OW_AX"), "A_OW_OWNER")
        self.assertEqual(merges.get("A_EMP_PAST"), "A_EMP_OWNER")

        # Leak-free hooks: masking A_OW_DOI / A_EMP_OWNER / A_INIT hides ORCID works, employments, and corrected insts.
        G_masked = collect_pairwise_evidence(authors, exclude_orcid_works_ids={"A_OW_DOI"})
        self.assertFalse(G_masked.has_edge("A_OW_OWNER", "A_OW_DOI"))
        self.assertTrue(G_masked.has_edge("A_OW_OWNER", "A_OW_AX"))

    def test_author_repo_canonical_ror_secondary_raw_affils_years_and_leak_free_masking(self):
        _env.fresh_staging()
        with get_staging_connection() as conn:
            conn.executemany(
                "INSERT INTO institutions (inst_id, canonical_inst_id, ror, display_name, location_code) VALUES (?, ?, ?, ?, ?)",
                [
                    ("I_CANON", None, "05a28rw58", "ETH Zurich", "CH"),
                    ("I_CHILD", "I_CANON", None, "ETH Zurich Dept", "CH"),
                    ("I_POST_GRAV", None, "042nb2s44", "MIT", "US"),
                ],
            )
            conn.execute(
                "INSERT INTO authors (author_id, name, orcid, orcid_latin_name) VALUES ('A1', 'K. Weber', '0000-0001-0000-0001', 'Klaus Weber')"
            )
            conn.executemany(
                "INSERT INTO papers (paper_id, title, year, venue_id, venue_name) VALUES (?, 'T', ?, 'V1', 'PRX Quantum')",
                [("P1", 2021), ("P2", 2025)],
            )
            conn.executemany(
                """INSERT INTO authorships
                   (paper_id, author_id, openalex_institution_id, corrected_institution_id, raw_affiliation_string, raw_affiliation_strings)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                [
                    ("P1", "A1", "I_CHILD", "I_POST_GRAV", "Primary Lab Zurich, Switzerland",
                     json.dumps(["Primary Lab Zurich, Switzerland", "Secondary Quantum Optics Group, ETH Zurich"])),
                    ("P2", "A1", "I_CHILD", None, None, None),
                ],
            )
            conn.commit()

        recs_full = {r.id: r for r in build_author_records(use_canonical=False)}
        a1 = recs_full["A1"]
        self.assertEqual((a1.year_min, a1.year_max), (2021, 2025))
        self.assertIn("05a28rw58", a1.inst_rors)  # resolved from canonical I_CANON even though I_CHILD had NULL ror.
        self.assertIn("secondary quantum optics group eth zurich", a1.raw_affils)
        self.assertEqual(a1.name_parts, ["klaus", "weber"])
        self.assertIn("I_POST_GRAV", a1.inst_ids)

        recs_masked = {
            r.id: r for r in build_author_records(
                use_canonical=False, mask_orcids={"A1"}, ignore_corrected_insts=True,
            )
        }
        a1m = recs_masked["A1"]
        self.assertIsNone(a1m.orcid)
        self.assertEqual(a1m.name_parts, ["k", "weber"])  # no orcid_latin_name leakage.
        self.assertNotIn("I_POST_GRAV", a1m.inst_ids)       # no post-merge corrected_institution_id leakage.
        self.assertIn("I_CANON", a1m.inst_ids)

    def test_fellegi_sunter_empirical_fit_multitopic_emb_and_signed_correlation_clustering(self):
        rng = np.random.default_rng(23)
        # 1. Empirical Fellegi-Sunter LLR fitting on clean synthetic same-ORCID positives & distinct-ORCID negatives.
        authors: list[AuthorRecord] = []
        for idx in range(25):
            oid = f"0000-0001-0000-{idx:04d}"
            v_base = rng.standard_normal(8).astype(np.float32)
            v_base /= np.linalg.norm(v_base)
            v_near = v_base + 0.08 * rng.standard_normal(8).astype(np.float32)
            v_near /= np.linalg.norm(v_near)
            v_far = rng.standard_normal(8).astype(np.float32)
            v_far /= np.linalg.norm(v_far)
            authors.append(AuthorRecord(
                id=f"P{idx}_a", name=f"Alex Surname{idx % 5}", orcid=oid,
                inst_ids={f"I{idx}"}, coauthors={f"C{idx}"}, subtopics={"T1/S1"},
                embedding=v_base, paper_embeddings=[v_base], paper_count_emb=3,
                year_min=2022, year_max=2024, paper_ids={f"wp{idx}a"},
            ))
            authors.append(AuthorRecord(
                id=f"P{idx}_b", name=f"A. Surname{idx % 5}", orcid=oid,
                inst_ids={f"I{idx}"}, coauthors={f"C{idx}"}, subtopics={"T1/S1"},
                embedding=v_near, paper_embeddings=[v_near], paper_count_emb=2,
                year_min=2023, year_max=2025, paper_ids={f"wp{idx}b"},
            ))
            # Distinct person sharing same surname block with disjoint inst/coauth/embedding
            authors.append(AuthorRecord(
                id=f"N{idx}", name=f"A. Surname{idx % 5}", orcid=f"0000-0002-0000-{idx:04d}",
                inst_ids={f"I_OTHER_{idx}"}, coauthors={f"C_OTHER_{idx}"}, subtopics={"T2/S9"},
                embedding=v_far, paper_embeddings=[v_far], paper_count_emb=1,
                year_min=2018, year_max=2019, paper_ids={f"wn{idx}"},
            ))
        fitted = fit_fellegi_sunter_model(authors, min_pos=15, min_neg=15, seed=7)
        self.assertIsNotNone(fitted)
        self.assertEqual(fitted["mode"], "fitted")
        self.assertGreater(fitted["oof_f05"], 0.85)

        # 2. Multi-topic top-k paper embedding recovers match where smeared centroid alone is mediocre.
        v_qec = np.array([1.0, 0.0, 0.0, 0.0], dtype=np.float32)
        v_opt = np.array([0.0, 1.0, 0.0, 0.0], dtype=np.float32)
        v_smeared = (v_qec + v_opt) / np.linalg.norm(v_qec + v_opt)
        multi = AuthorRecord(
            id="MT1", name="Elena Rossi", embedding=v_smeared,
            paper_embeddings=[v_qec, v_opt], paper_count_emb=2, paper_ids={"pm1", "pm2"},
            year_min=2022, year_max=2024,
        )
        single = AuthorRecord(
            id="MT2", name="Elena Rossi", embedding=v_opt,
            paper_embeddings=[v_opt], paper_count_emb=1, paper_ids={"pm3"},
            year_min=2024, year_max=2024,
        )
        feats_mt, _, meta_mt = extract_pair_features(multi, single)
        self.assertGreater(meta_mt["emb_sim"], 0.85)  # 0.4 * 0.707 + 0.6 * 1.0 = 0.883 > smeared 0.707.
        self.assertAlmostEqual(feats_mt["year_continuity"], 1.0, places=6)

        # 3. Signed correlation clustering refuses joining a node when negative edges outweigh a positive bridge edge.
        x1 = AuthorRecord(id="X1", name="Samir Bose", paper_ids={"px1"})
        x2 = AuthorRecord(id="X2", name="Samir Bose", paper_ids={"px2"})
        x3 = AuthorRecord(id="X3", name="Samir Bose", paper_ids={"px3"})
        G_neg = nx.Graph()
        G_neg.add_edge("X1", "X2", weight=3.5, reasons=["name_match", "shared_inst"])
        G_neg.add_edge("X2", "X3", weight=2.2, reasons=["name_match", "shared_inst"])     # signed +0.2
        G_neg.add_edge("X1", "X3", weight=0.6, reasons=["name_match", "low_embedding_sim"])  # signed -1.4 -> sum -1.2 < 0.
        merges_neg, ref_neg = apply_scored_merges(G_neg, [x1, x2, x3], audit=False)
        self.assertEqual(merges_neg, {"X2": "X1"})
        self.assertEqual(ref_neg["negative correlation linkage"], 1)

    def test_full_name_records_compatible_enforces_surname_and_blocks_transitive_bridge(self):
        self.assertFalse(_full_name_records_compatible(("maria", "garcia"), ("maria", "lopez")))
        self.assertTrue(_full_name_records_compatible(("maria", "garcia"), ("maria", "garcialopez")))
        self.assertTrue(_full_name_records_compatible(("wei", "chen"), ("chen", "wei")))
        self.assertTrue(_full_name_records_compatible(("milena", "novakovic"), ("milena", "petrovic"), allow_surname_change=True))

        a1 = AuthorRecord(id="M1", name="Maria Garcia", paper_ids={"p1"})
        a2 = AuthorRecord(id="M2", name="Maria Garcia-Lopez", paper_ids={"p2"})
        a3 = AuthorRecord(id="M3", name="Maria Lopez", paper_ids={"p3"})
        G = nx.Graph()
        G.add_edge("M1", "M2", weight=3.5, reasons=["name_match", "shared_inst"])
        G.add_edge("M2", "M3", weight=3.0, reasons=["name_match", "shared_inst"])
        merges, refused = apply_scored_merges(G, [a1, a2, a3], audit=False)
        self.assertEqual(merges, {"M2": "M1"})
        self.assertEqual(refused.get("different full names"), 1)


if __name__ == "__main__":
    unittest.main()
