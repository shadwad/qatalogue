import unittest

import _env
from pipeline.db.connection import get_staging_connection
from pipeline.stages.reset import reset_decisions


class Reset(unittest.TestCase):
    def test_every_decision_is_cleared_and_openalex_ids_come_back(self):
        _env.fresh_staging()
        with get_staging_connection() as conn:
            conn.execute("INSERT INTO authors (author_id, name, canonical_author_id) VALUES ('A1', 'Wei Wang', 'A0'), "
                         "('A1_split_1', 'Wei Wang', NULL)")
            conn.execute("INSERT INTO authorships (paper_id, author_id, openalex_author_id, openalex_institution_id, "
                         "corrected_institution_id) VALUES ('p1', 'A1_split_1', 'A1', 'I1', 'I2')")
            conn.execute("INSERT INTO institutions (inst_id, location_code, ror, canonical_inst_id, openalex_ror, "
                         "openalex_location_code) VALUES ('I1', 'XB', 'y', 'I9', 'x', 'XA')")
            conn.execute("INSERT INTO recovered_affiliations VALUES ('p1', 'A1', 'I1', 's', 'same string')")
            conn.execute("INSERT INTO anomalous_affiliations VALUES ('p1', 'A1', 20, 'exploded')")
            conn.execute("INSERT INTO cleared_orcids VALUES ('A1', '0000-0001-2345-6789', 'swapped')")
            conn.commit()
        counts = reset_decisions()
        with get_staging_connection() as conn:
            self.assertEqual(conn.execute("SELECT author_id FROM authors").fetchall(), [("A1",)])
            self.assertIsNone(conn.execute("SELECT canonical_author_id FROM authors").fetchone()[0])
            self.assertEqual(conn.execute("SELECT author_id, corrected_institution_id FROM authorships").fetchone(), ("A1", None))
            # The working ROR id and location go back to what OpenAlex gave.
            self.assertEqual(conn.execute("SELECT location_code, ror, canonical_inst_id FROM institutions").fetchone(), ("XA", "x", None))
            for table in ("recovered_affiliations", "anomalous_affiliations", "cleared_orcids"):
                self.assertEqual(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0], 0)
        self.assertEqual(counts["split authors removed"], 1)
        self.assertEqual(counts["anomalous affiliations cleared"], 1)
        self.assertEqual(counts["cleared orcids cleared"], 1)
        self.assertEqual(counts["institution locations restored"], 1)

    def test_institutions_the_merge_added_are_removed_and_duplicates_stay(self):
        _env.fresh_staging()
        with get_staging_connection() as conn:
            conn.execute("INSERT INTO authorships (paper_id, author_id, openalex_author_id, openalex_institution_id) "
                         "VALUES ('p1', 'A1', 'A1', 'I1')")
            conn.executemany("INSERT INTO institutions (inst_id, display_name, openalex_location_code, location_code) "
                             "VALUES (?, ?, ?, ?)",
                             [("I1", "Imported", "XA", "XA"), ("Q_LAB", "Curated lab", None, "XC"),
                              ("ROR_0abc", "From the ROR dump", None, "XD")])
            conn.execute("INSERT INTO duplicate_papers VALUES ('p2', 'p1', '10.1/x')")
            conn.execute("INSERT INTO paper_coalesced (paper_id, doi) VALUES ('p1', '10.1/x')")
            conn.commit()
        counts = reset_decisions()
        with get_staging_connection() as conn:
            self.assertEqual(conn.execute("SELECT inst_id FROM institutions").fetchall(), [("I1",)])
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM duplicate_papers").fetchone()[0], 1)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM paper_coalesced").fetchone()[0], 1)
        self.assertEqual(counts["added institutions removed"], 2)

    def test_running_it_twice_changes_nothing_the_second_time(self):
        reset_decisions()
        second = reset_decisions()
        self.assertTrue(all(n == 0 for n in second.values()), second)


if __name__ == "__main__":
    unittest.main()
