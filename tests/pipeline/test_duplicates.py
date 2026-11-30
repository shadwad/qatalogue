"""Papers OpenAlex holds twice: which copy is kept, and that the merging and the served build leave the others out."""
import struct
import unittest

import _env
from pipeline.db.author_repo import build_author_records
from pipeline.db.connection import get_staging_connection
from pipeline.stages.duplicates import _is_sequel_or_distinct, _norm_title, find_duplicate_papers
from pipeline.stages.reset import reset_decisions

VENUE = "S4210195673"   # PRX Quantum, in the scope


def paper(conn, paper_id, doi, year=2024):
    conn.execute("INSERT INTO papers (paper_id, title, year, venue_id, venue_name, doi) VALUES (?, ?, ?, ?, 'PRX Quantum', ?)",
                 (paper_id, paper_id, year, VENUE, doi))


def authors(conn, paper_id, *ids):
    """One authorship per entry: an OpenAlex author id, or None for an author OpenAlex has no id for."""
    for n, openalex_id in enumerate(ids):
        author = openalex_id or f"{paper_id}-anon{n}"
        conn.execute("INSERT OR IGNORE INTO authors (author_id, name) VALUES (?, ?)", (author, f"Name {author}"))
        conn.execute("INSERT INTO authorships (paper_id, author_id, openalex_author_id) VALUES (?, ?, ?)",
                     (paper_id, author, openalex_id))


def set_aside():
    with get_staging_connection() as conn:
        return dict(conn.execute("SELECT paper_id, canonical_paper_id FROM duplicate_papers"))


class Duplicates(unittest.TestCase):
    def setUp(self):
        _env.fresh_staging()

    def test_the_copy_with_more_author_ids_is_kept(self):
        with get_staging_connection() as conn:
            paper(conn, "W1", "10.1/x"); authors(conn, "W1", "A1", None, None)
            paper(conn, "W9", "10.1/X"); authors(conn, "W9", "A1", "A2", "A3")   # the DOI differs only in case
            conn.commit()
        self.assertEqual(find_duplicate_papers(), 1)
        self.assertEqual(set_aside(), {"W1": "W9"})

    def test_a_tie_goes_to_the_lowest_id_and_unique_papers_are_untouched(self):
        with get_staging_connection() as conn:
            paper(conn, "W7", "10.1/y"); authors(conn, "W7", "A1", "A2")
            paper(conn, "W3", "10.1/y"); authors(conn, "W3", "A1", "A2")
            paper(conn, "W5", "10.1/z"); authors(conn, "W5", "A1")
            conn.commit()
        find_duplicate_papers()
        self.assertEqual(set_aside(), {"W7": "W3"})

    def test_a_research_paper_is_kept_over_a_review_with_more_authors(self):
        with get_staging_connection() as conn:
            paper(conn, "W1", "10.1/r"); authors(conn, "W1", "A1")
            paper(conn, "W2", "10.1/r"); authors(conn, "W2", "A1", "A2", "A3")
            conn.execute("CREATE TABLE paper_classes (paper_id TEXT, kind TEXT, is_research INTEGER, reason TEXT)")
            conn.execute("INSERT INTO paper_classes VALUES ('W2', 'review', 0, 'publisher type')")
            conn.commit()
        find_duplicate_papers()
        self.assertEqual(set_aside(), {"W2": "W1"})

    def test_copies_outside_the_scope_are_not_this_stage_s_business(self):
        with get_staging_connection() as conn:
            paper(conn, "W1", "10.1/o", year=2024); authors(conn, "W1", "A1")
            paper(conn, "W2", "10.1/o", year=2010); authors(conn, "W2", "A1")   # before the scope's first year
            conn.commit()
        self.assertEqual(find_duplicate_papers(), 0)

    def test_running_again_gives_the_same_table_and_the_merge_reset_keeps_it(self):
        with get_staging_connection() as conn:
            paper(conn, "W1", "10.1/x"); authors(conn, "W1", "A1")
            paper(conn, "W2", "10.1/x"); authors(conn, "W2", "A1")
            conn.commit()
        find_duplicate_papers()
        first = set_aside()
        find_duplicate_papers()
        self.assertEqual(set_aside(), first)
        reset_decisions()  # the merge's reset: deduplication is its own step and keeps its decisions
        self.assertEqual(set_aside(), first)

    def test_the_merging_ignores_the_copy(self):
        with get_staging_connection() as conn:
            paper(conn, "W1", "10.1/m"); authors(conn, "W1", "A1", "A2")
            paper(conn, "W2", "10.1/m"); authors(conn, "W2", "A1", None)
            conn.commit()
        find_duplicate_papers()      # keeps W1 (two author ids), sets W2 aside
        records = {r.id: r for r in build_author_records()}
        self.assertEqual(records["A1"].paper_ids, {"W1"})
        self.assertEqual(records["A1"].coauthors, {"A2"})                  # not the copy's anonymous author
        self.assertEqual(records["W2-anon1"].paper_ids, set())             # that author is on no kept paper

    def test_title_and_author_overlap_deduplicates_repository_copy_preferring_venue_doi_prefix(self):
        import json, os
        orig_scope = os.environ["SCOPE_PATH"]
        scope_with_pfx = _env.SCRATCH / "scope_pfx.json"
        scope_with_pfx.write_text(json.dumps({
            "years": {"start": 2017, "end": 2026},
            "corpus_topics": [{"openalex_id": "T10020", "name": "QIST"}],
            "venues": [{"openalex_id": VENUE, "name": "PRX Quantum", "requires_topic_filter": True, "doi_prefix": "10.1103"}],
        }), encoding="utf-8")
        # Re-point SCOPE_PATH in scope module temporarily via monkeypatch on pipeline.core.scope.SCOPE_PATH
        from pipeline.core import scope as scope_mod
        orig_mod_path = scope_mod.SCOPE_PATH
        scope_mod.SCOPE_PATH = scope_with_pfx
        try:
            with get_staging_connection() as conn:
                title = "Bosonic Quantum Error Correction with Neutral Atoms in Optical Dipole Traps"
                conn.execute("INSERT INTO papers (paper_id, title, year, venue_id, venue_name, doi) VALUES ('W_PUB', ?, 2025, ?, 'PRX Quantum', '10.1103/prxquantum.6.010301')", (title, VENUE))
                conn.execute("INSERT INTO papers (paper_id, title, year, venue_id, venue_name, doi) VALUES ('W_REPO', ?, 2025, ?, 'PRX Quantum', '10.18154/rwth-2025-00002')", (title, VENUE))
                # Distinct paper with the same title but completely different authors must stay separate.
                conn.execute("INSERT INTO papers (paper_id, title, year, venue_id, venue_name, doi) VALUES ('W_OTHER', ?, 2025, ?, 'PRX Quantum', '10.1103/prxquantum.6.020309')", (title, VENUE))
                conn.executemany(
                    "INSERT INTO authors (author_id, name) VALUES (?, ?)",
                    [("A1", "Alice Mueller"), ("A2", "Bob Klein"), ("A3", "Carol Tanaka"), ("A4", "Dave Sato"), ("A5", "Eve Braun")],
                )
                conn.executemany(
                    "INSERT INTO authorships (paper_id, author_id, openalex_author_id) VALUES (?, ?, ?)",
                    [
                        ("W_PUB", "A1", "A1"), ("W_PUB", "A2", "A2"),
                        ("W_REPO", "A1", "A1"), ("W_REPO", "A2", "A2"), ("W_REPO", "A5", "A5"),  # repo even has more authors
                        ("W_OTHER", "A3", "A3"), ("W_OTHER", "A4", "A4"),
                    ],
                )
                conn.commit()
            self.assertEqual(find_duplicate_papers(), 1)
            self.assertEqual(set_aside(), {"W_REPO": "W_PUB"})
        finally:
            scope_mod.SCOPE_PATH = orig_mod_path
            os.environ["SCOPE_PATH"] = orig_scope

    def test_verified_arxiv_id_deduplicates_copies_with_different_titles(self):
        with get_staging_connection() as conn:
            paper(conn, "W1", "10.1103/prxquantum.5.010301"); authors(conn, "W1", "A1", "A2")
            paper(conn, "W2", None); authors(conn, "W2", "A1")
            conn.executemany(
                "INSERT INTO paper_text (paper_id, arxiv_id, arxiv_status) VALUES (?, ?, 'ok')",
                [("W1", "2401.12345"), ("W2", "2401.12345")],
            )
            conn.commit()
        self.assertEqual(find_duplicate_papers(), 1)
        self.assertEqual(set_aside(), {"W2": "W1"})

    def test_canonical_doi_deduplicates_repository_copy_into_publisher_paper(self):
        with get_staging_connection() as conn:
            conn.execute(
                "INSERT INTO papers (paper_id, title, year, venue_id, venue_name, doi) VALUES ('W_PUB', 'Publisher Title About Qubits', 2025, ?, 'PRX Quantum', '10.1103/prxquantum.6.020301')",
                (VENUE,),
            )
            conn.execute(
                "INSERT INTO papers (paper_id, title, year, venue_id, venue_name, doi) VALUES ('W_REPO', 'Different Repo Copy Title', 2025, ?, 'PRX Quantum', '10.5281/zenodo.999999')",
                (VENUE,),
            )
            authors(conn, "W_PUB", "A1", "A2")
            authors(conn, "W_REPO", "A1")
            conn.execute(
                "INSERT INTO paper_text (paper_id, canonical_doi) VALUES ('W_REPO', '10.1103/prxquantum.6.020301')"
            )
            conn.commit()
        self.assertEqual(find_duplicate_papers(), 1)
        self.assertEqual(set_aside(), {"W_REPO": "W_PUB"})

    def test_pass4_aps_2025_near_duplicate_with_anonymous_stub_and_embeddings(self):
        def emb_blob(vals):
            return struct.pack(f"<{len(vals)}f", *vals)

        with get_staging_connection() as conn:
            conn.execute("""CREATE TABLE IF NOT EXISTS paper_embeddings (
                paper_id TEXT PRIMARY KEY, model TEXT NOT NULL, text_hash TEXT NOT NULL, dim INTEGER NOT NULL, vec BLOB NOT NULL
            )""")
            conn.execute(
                "INSERT INTO papers (paper_id, title, year, venue_id, venue_name, doi) VALUES "
                "('W_DOT', 'Double unstable avoided crossings and complex-domain-pattern formation in spin-orbit-coupled spin-1 condensates', 2025, ?, 'PRX Quantum', '10.1103/physreva.111.000003')",
                (VENUE,),
            )
            conn.execute(
                "INSERT INTO papers (paper_id, title, year, venue_id, venue_name, doi) VALUES "
                "('W_SHORT', 'Double unstable avoided crossings and complex domain patterns formation in spin-orbit coupled spin-1 condensates', 2025, ?, 'PRX Quantum', '10.1103/aaaa-1b2c')",
                (VENUE,),
            )
            conn.executemany(
                "INSERT INTO authors (author_id, name) VALUES (?, ?)",
                [("A1", "Henrique Costa"), ("A2", "Rohan Nair"), ("ANON", "Anonymous")],
            )
            conn.executemany(
                "INSERT INTO authorships (paper_id, author_id, openalex_author_id) VALUES (?, ?, ?)",
                [("W_DOT", "A1", "A1"), ("W_DOT", "A2", "A2"), ("W_SHORT", "ANON", None)],
            )
            conn.executemany(
                "INSERT INTO paper_embeddings VALUES (?, 'm1', 'h', 4, ?)",
                [
                    ("W_DOT", emb_blob([1.0, 0.0, 0.0, 0.0])),
                    ("W_SHORT", emb_blob([0.999, 0.04, 0.0, 0.0])),
                ],
            )
            conn.commit()
        self.assertEqual(find_duplicate_papers(), 1)
        self.assertEqual(set_aside(), {"W_SHORT": "W_DOT"})

    def test_pass4_title_similarity_deduplicates_minor_edit_with_author_overlap(self):
        with get_staging_connection() as conn:
            conn.execute(
                "INSERT INTO papers (paper_id, title, year, venue_id, venue_name, doi) VALUES "
                "('W_A', 'Double unstable avoided crossings and complex-domain-pattern formation in spin-orbit-coupled condensates', 2025, ?, 'PRX Quantum', '10.1103/physreva.111.000003')",
                (VENUE,),
            )
            conn.execute(
                "INSERT INTO papers (paper_id, title, year, venue_id, venue_name, doi) VALUES "
                "('W_B', 'Double unstable avoided crossings and complex domain patterns formation in spin-orbit coupled condensates', 2025, ?, 'PRX Quantum', '10.1103/aaaa-1b2c')",
                (VENUE,),
            )
            conn.executemany(
                "INSERT INTO authors (author_id, name) VALUES (?, ?)",
                [("A1", "Alice Mueller"), ("A2", "Bob Klein")],
            )
            conn.executemany(
                "INSERT INTO authorships (paper_id, author_id, openalex_author_id) VALUES (?, ?, ?)",
                [("W_A", "A1", "A1"), ("W_A", "A2", "A2"), ("W_B", "A1", "A1"), ("W_B", "A2", "A2")],
            )
            conn.commit()
        self.assertEqual(find_duplicate_papers(), 1)
        self.assertEqual(set_aside(), {"W_B": "W_A"})

    def test_pass4_sequel_and_distinct_guards_prevent_false_merges(self):
        self.assertTrue(_is_sequel_or_distinct(
            _norm_title("Curved vortex surfaces in superfluids. I. Unequal-frequency rotations"),
            _norm_title("Curved vortex surfaces in superfluids. II. Equal-frequency rotations"),
        ))
        self.assertTrue(_is_sequel_or_distinct(
            _norm_title("Local distinguishability of five orthogonal product states"),
            _norm_title("Local distinguishability of six orthogonal product states"),
        ))
        self.assertTrue(_is_sequel_or_distinct(
            _norm_title("Quantum steganography over noisy channels: Achievability and bounds"),
            _norm_title("Quantum steganography over noiseless channels: Achievability and bounds"),
        ))
        self.assertTrue(_is_sequel_or_distinct(
            _norm_title("Detecting quantum critical points at finite temperature"),
            _norm_title("Detecting quantum critical points at finite temperature: Further models"),
        ))
        self.assertTrue(_is_sequel_or_distinct(
            _norm_title("Entanglement bounds in 2D spin lattices"),
            _norm_title("Entanglement bounds in 3D spin lattices"),
        ))
        self.assertTrue(_is_sequel_or_distinct(
            _norm_title("Surface code thresholds under biased noise"),
            _norm_title("Comment on Surface code thresholds under biased noise"),
        ))
        self.assertFalse(_is_sequel_or_distinct(
            _norm_title("Perturbation-theory approach for predicting vibronic selectivity by entangled-photon-pair absorption"),
            _norm_title("Perturbation theory scope for predicting vibronic selectivity by entangled two photon absorption"),
        ))

        def emb_blob(vals):
            return struct.pack(f"<{len(vals)}f", *vals)

        with get_staging_connection() as conn:
            conn.execute("""CREATE TABLE IF NOT EXISTS paper_embeddings (
                paper_id TEXT PRIMARY KEY, model TEXT NOT NULL, text_hash TEXT NOT NULL, dim INTEGER NOT NULL, vec BLOB NOT NULL
            )""")
            # Sequel pair with high cosine (0.995) and identical authors must stay separate.
            conn.execute(
                "INSERT INTO papers (paper_id, title, year, venue_id, venue_name, doi) VALUES "
                "('W_NOISY', 'Quantum steganography over noisy channels: Achievability and bounds', 2024, ?, 'PRX Quantum', '10.1103/prxquantum.5.010301')",
                (VENUE,),
            )
            conn.execute(
                "INSERT INTO papers (paper_id, title, year, venue_id, venue_name, doi) VALUES "
                "('W_CLEAN', 'Quantum steganography over noiseless channels: Achievability and bounds', 2024, ?, 'PRX Quantum', '10.1103/prxquantum.5.010302')",
                (VENUE,),
            )
            # Low-embedding (0.94) distinct follow-up with high title similarity must stay separate.
            conn.execute(
                "INSERT INTO papers (paper_id, title, year, venue_id, venue_name, doi) VALUES "
                "('W_DARK', 'On-demand generation of dark soliton trains in Bose-Einstein condensates', 2024, ?, 'PRX Quantum', '10.1103/prxquantum.5.020301')",
                (VENUE,),
            )
            conn.execute(
                "INSERT INTO papers (paper_id, title, year, venue_id, venue_name, doi) VALUES "
                "('W_DB', 'On-demand generation of dark-bright soliton trains in Bose-Einstein condensates', 2024, ?, 'PRX Quantum', '10.1103/prxquantum.5.020302')",
                (VENUE,),
            )
            conn.executemany(
                "INSERT INTO authors (author_id, name) VALUES (?, ?)",
                [("A1", "Alice Mueller"), ("A2", "Bob Klein")],
            )
            conn.executemany(
                "INSERT INTO authorships (paper_id, author_id, openalex_author_id) VALUES (?, ?, ?)",
                [
                    ("W_NOISY", "A1", "A1"), ("W_NOISY", "A2", "A2"),
                    ("W_CLEAN", "A1", "A1"), ("W_CLEAN", "A2", "A2"),
                    ("W_DARK", "A1", "A1"), ("W_DARK", "A2", "A2"),
                    ("W_DB", "A1", "A1"), ("W_DB", "A2", "A2"),
                ],
            )
            conn.executemany(
                "INSERT INTO paper_embeddings VALUES (?, 'm1', 'h', 4, ?)",
                [
                    ("W_NOISY", emb_blob([1.0, 0.0, 0.0, 0.0])),
                    ("W_CLEAN", emb_blob([0.999, 0.04, 0.0, 0.0])),
                    ("W_DARK", emb_blob([0.0, 0.0, 1.0, 0.0])),
                    ("W_DB", emb_blob([0.0, 0.0, 0.94, 0.34])),
                ],
            )
            conn.commit()
        self.assertEqual(find_duplicate_papers(), 0)
        self.assertEqual(set_aside(), {})

    def test_pmid_and_pmcid_deduplicate_copies_and_deduplicate_script_runs(self):
        from pipeline.scripts import deduplicate_papers

        with get_staging_connection() as conn:
            conn.executemany(
                "INSERT INTO papers (paper_id, title, year, venue_id, venue_name, doi, pmid, pmcid) "
                "VALUES (?, ?, 2024, ?, 'PRX Quantum', ?, ?, ?)",
                [
                    ("W_PM1", "Primary Paper Title Alpha", VENUE, "10.1103/prxquantum.5.010301", "39111111", None),
                    ("W_PM2", "Short Copy Title", VENUE, None, "39111111", None),
                    ("W_PMC1", "Primary Paper Title Beta", VENUE, "10.1103/prxquantum.5.010302", None, "PMC9988776"),
                    ("W_PMC2", "Mirror Copy Title", VENUE, None, None, "pmc9988776"),
                ],
            )
            authors(conn, "W_PM1", "A1", "A2")
            authors(conn, "W_PM2", "A1")
            authors(conn, "W_PMC1", "A3", "A4")
            authors(conn, "W_PMC2", "A3")
            conn.commit()

        deduplicate_papers.main()
        self.assertEqual(set_aside(), {"W_PM2": "W_PM1", "W_PMC2": "W_PMC1"})

    def test_exploded_institutions_do_not_outrank_clean_copy_and_metadata_coalesces(self):
        with get_staging_connection() as conn:
            conn.executemany(
                "INSERT INTO papers (paper_id, title, year, venue_id, venue_name, doi, pmid) VALUES (?, 'Test Title', 2024, ?, 'PRX Quantum', '10.1103/prxquantum.5.010301', ?)",
                [
                    ("W_CLEAN", VENUE, None),
                    ("W_EXPLODED", VENUE, "39887766"),
                ],
            )
            conn.executemany(
                "INSERT INTO authors (author_id, name) VALUES (?, ?)",
                [("A1", "Alice Smith"), ("A2", "Bob Jones")],
            )
            # W_CLEAN has 2 distinct affiliated authors; W_EXPLODED has 1 author exploded across 10 institutions.
            conn.executemany(
                "INSERT INTO authorships (paper_id, author_id, openalex_author_id, openalex_institution_id) VALUES (?, ?, ?, ?)",
                [("W_CLEAN", "A1", "A1", "I1"), ("W_CLEAN", "A2", "A2", "I2")]
                + [("W_EXPLODED", "A1", "A1", f"I_{k}") for k in range(10)],
            )
            conn.executemany(
                "INSERT INTO paper_text (paper_id, abstract_crossref, arxiv_id, arxiv_status, grants, is_retracted) VALUES (?, ?, ?, ?, ?, ?)",
                [
                    ("W_CLEAN", None, None, None, None, 0),
                    ("W_EXPLODED", "Recovered Crossref abstract.", "2401.99999", "ok", '[["NSF","123"]]', 1),
                ],
            )
            conn.commit()
        self.assertEqual(find_duplicate_papers(), 1)
        self.assertEqual(set_aside(), {"W_EXPLODED": "W_CLEAN"})
        with get_staging_connection() as conn:
            pmid = conn.execute("SELECT pmid FROM papers_effective WHERE paper_id='W_CLEAN'").fetchone()[0]
            pt = conn.execute(
                "SELECT abstract_crossref, arxiv_id, arxiv_status, grants, is_retracted FROM paper_text_effective WHERE paper_id='W_CLEAN'"
            ).fetchone()
            raw_pmid = conn.execute("SELECT pmid FROM papers WHERE paper_id='W_CLEAN'").fetchone()[0]
            raw_pt = conn.execute(
                "SELECT abstract_crossref, arxiv_id, is_retracted FROM paper_text WHERE paper_id='W_CLEAN'").fetchone()
        self.assertEqual(pmid, "39887766")
        self.assertEqual(pt, ("Recovered Crossref abstract.", "2401.99999", "ok", '[["NSF","123"]]', 1))
        # The raw rows keep what OpenAlex and the enrichment stored, so the next run decides from the same data.
        self.assertEqual((raw_pmid, raw_pt), (None, (None, None, 0)))

    def test_combined_values_are_redecided_and_never_feed_the_next_comparison(self):
        with get_staging_connection() as conn:
            paper(conn, "W1", "10.1/a"); authors(conn, "W1", "A1", "A2")
            paper(conn, "W2", "10.1/b"); authors(conn, "W2", "A1")
            conn.execute("UPDATE papers SET title = 'A sufficiently long shared title for matching' WHERE paper_id IN ('W1', 'W2')")
            conn.execute("UPDATE papers SET pmid = '123' WHERE paper_id = 'W2'")
            conn.commit()
        find_duplicate_papers()   # the same title and authors: W1 kept (more author ids), W2 set aside
        self.assertEqual(set_aside(), {"W2": "W1"})
        with get_staging_connection() as conn:
            self.assertEqual(conn.execute("SELECT pmid FROM papers_effective WHERE paper_id='W1'").fetchone(), ("123",))
            self.assertEqual(conn.execute("SELECT pmid FROM papers WHERE paper_id='W1'").fetchone(), (None,))
            conn.execute("UPDATE papers SET title = 'A different title for the second record now' WHERE paper_id = 'W2'")
            conn.commit()
        # Once the copies no longer match, nothing of the earlier decision is left: the PMID W1 took from W2 was never
        # written into W1's row, so it cannot make them match by PMID.
        self.assertEqual(find_duplicate_papers(), 0)
        with get_staging_connection() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM paper_coalesced").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT pmid FROM papers_effective WHERE paper_id='W1'").fetchone(), (None,))

    def test_pass4_refuses_transitive_chaining_beyond_one_year_span(self):
        with get_staging_connection() as conn:
            conn.executemany(
                "INSERT INTO papers (paper_id, title, year, venue_id, venue_name, doi) VALUES (?, ?, ?, ?, 'PRX Quantum', NULL)",
                [
                    ("W_Y22", "Quantum fault tolerance in bosonic superconducting cavity architectures", 2022, VENUE),
                    ("W_Y23", "Quantum fault tolerance in bosonic superconducting cavity architecture", 2023, VENUE),
                    ("W_Y24", "Quantum fault tolerance in bosonic superconducting cavity architectures", 2024, VENUE),
                ],
            )
            conn.executemany(
                "INSERT INTO authors (author_id, name) VALUES (?, ?)",
                [("A1", "Alice Mueller"), ("A2", "Bob Klein")],
            )
            conn.executemany(
                "INSERT INTO authorships (paper_id, author_id, openalex_author_id) VALUES (?, ?, ?)",
                [
                    ("W_Y22", "A1", "A1"), ("W_Y22", "A2", "A2"),
                    ("W_Y23", "A1", "A1"), ("W_Y23", "A2", "A2"),
                    ("W_Y24", "A1", "A1"), ("W_Y24", "A2", "A2"),
                ],
            )
            conn.commit()
        # Pass 3 links exact identical titles W_Y22 & W_Y24 only if same exact normalized title;
        # here give W_Y24 a slight variation so all three go through Pass 4 only.
        with get_staging_connection() as conn:
            conn.execute(
                "UPDATE papers SET title = 'Quantum fault tolerance in bosonic superconducting cavities architecture' WHERE paper_id = 'W_Y24'"
            )
            conn.commit()
        find_duplicate_papers()
        dups = set_aside()
        # W_Y22 and W_Y24 are 2 years apart so they must not be transitively merged into the same group.
        canon = lambda pid: dups.get(pid, pid)
        self.assertNotEqual(canon("W_Y22"), canon("W_Y24"))


if __name__ == "__main__":
    unittest.main()
