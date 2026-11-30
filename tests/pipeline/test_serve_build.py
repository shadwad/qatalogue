import gzip
import json
import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import _env

_env.init()
from pipeline.clients import ror_client
from pipeline.core import publish
from pipeline.core.scope import load_scope
from pipeline.db.connection import SERVE_TMP_PATH, get_cache_connection, get_staging_connection
from pipeline.scripts import build_geo, check_build
import test_credit


class ServeCompactionAndIdentityTests(unittest.TestCase):
    def test_orcid_coalescence_latin_and_full_names_orphan_removal_and_without_rowid(self):
        test_credit.stage()
        with get_staging_connection() as conn:
            # Child A2 holds unique ORCID -> must coalesce onto canonical A (whose orcid is NULL).
            conn.execute("UPDATE authors SET orcid = '0000-0002-1825-0097' WHERE author_id = 'A2'")
            # Cyrillic canonical author with Latin raw_author_name -> upgraded to Latin & searchable in authors_fts.
            conn.execute("INSERT INTO authors (author_id, name, orcid) VALUES ('A_CYR', 'Иван Петрович Иванов', '0000-0003-0000-1111')")
            conn.execute(
                "INSERT INTO authorships (paper_id, author_id, openalex_author_id, openalex_institution_id, raw_author_name) "
                "VALUES ('P1', 'A_CYR', 'A_CYR', 'I1', 'I. P. Ivanov')"
            )
            # Initial-only canonical A_INIT with merged NO_ID child carrying full name -> upgrades display name.
            conn.executemany(
                "INSERT INTO authors (author_id, name, canonical_author_id) VALUES (?, ?, ?)",
                [("A_INIT", "W. Wang", None), ("NO_ID_W1_0", "Wei Wang", "A_INIT")],
            )
            conn.execute(
                "INSERT INTO authorships (paper_id, author_id, openalex_author_id, openalex_institution_id) "
                "VALUES ('P2', 'A_INIT', 'A_INIT', 'I1')"
            )
            # Orphan author & orphan institution (only on review P4, 0 served papers).
            conn.execute("INSERT INTO authors (author_id, name) VALUES ('A_ORPHAN', 'Orphan Author')")
            conn.execute("INSERT INTO institutions (inst_id, display_name, location_code) VALUES ('I_ORPHAN', 'Orphan Inst', 'US')")
            conn.execute(
                "INSERT INTO authorships (paper_id, author_id, openalex_author_id, openalex_institution_id) "
                "VALUES ('P4', 'A_ORPHAN', 'A_ORPHAN', 'I_ORPHAN')"
            )
            conn.commit()

        db = test_credit.build()
        try:
            # 1. Child ORCID coalesced onto canonical A.
            self.assertEqual(
                db.execute("SELECT orcid FROM authors WHERE author_id = 'A'").fetchone(),
                ("0000-0002-1825-0097",),
            )
            # 2. Cyrillic and initial-only canonical names upgraded & indexed in authors_fts.
            self.assertEqual(
                db.execute("SELECT name FROM authors WHERE author_id = 'A_CYR'").fetchone(),
                ("I. P. Ivanov",),
            )
            self.assertEqual(
                db.execute("SELECT name FROM authors WHERE author_id = 'A_INIT'").fetchone(),
                ("Wei Wang",),
            )
            self.assertEqual(
                db.execute("SELECT COUNT(*) FROM authors_fts WHERE authors_fts MATCH '\"Ivanov\"'").fetchone()[0],
                1,
            )
            # 3. Orphan author and orphan institution excluded from serve tables and FTS.
            self.assertEqual(db.execute("SELECT COUNT(*) FROM authors WHERE author_id = 'A_ORPHAN'").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM institutions WHERE inst_id = 'I_ORPHAN'").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM authors_fts WHERE author_id = 'A_ORPHAN'").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM institutions_fts WHERE inst_id = 'I_ORPHAN'").fetchone()[0], 0)
            # 4. Unused tables dropped; composite-PK and entity tables use WITHOUT ROWID with 8 KB pages.
            tables = dict(db.execute("SELECT name, sql FROM sqlite_master WHERE type='table'").fetchall())
            for dropped in ("excluded_papers", "paper_venues", "paper_subtopics", "venue_dimension"):
                self.assertNotIn(dropped, tables)
            for t in (
                "authors",
                "institutions",
                "author_paper_facts",
                "author_institution_paper_facts",
                "paper_topics",
                "paper_platforms",
                "performance_summary",
                "performance_summary_dimensions",
                "performance_summary_contributors",
            ):
                self.assertIn("WITHOUT ROWID", (tables.get(t) or "").upper(), f"{t} missing WITHOUT ROWID")
            self.assertEqual(db.execute("PRAGMA page_size").fetchone()[0], 8192)
            # 5. Compacted summary & entity schemas: no duplicate total_count, no canonical_author_id or paper_facts.topics,
            #    no redundant author/inst unique indexes, institution-only contributors, and trigram remove_diacritics 1.
            dim_ddl = tables["performance_summary_dimensions"]
            self.assertIn("PRIMARY KEY (entity_type, dimension_type, dimension_value, year, entity_id)", dim_ddl)
            dim_cols = [r[1] for r in db.execute("PRAGMA table_info(performance_summary_dimensions)")]
            self.assertNotIn("faculty_count", dim_cols)
            self.assertNotIn("total_count", dim_cols)
            self.assertNotIn("canonical_author_id", [r[1] for r in db.execute("PRAGMA table_info(authors)")])
            pf_cols = [r[1] for r in db.execute("PRAGMA table_info(paper_facts)")]
            self.assertNotIn("topics", pf_cols)
            self.assertIn("publication_date", pf_cols)
            indexes = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='index'")}
            self.assertNotIn("idx_perf_summary_dimensions_filter", indexes)
            self.assertNotIn("idx_authors_author_id", indexes)
            self.assertNotIn("idx_institutions_inst_id", indexes)
            self.assertEqual(
                db.execute("SELECT COUNT(*) FROM performance_summary_contributors WHERE entity_type <> 'institution'").fetchone()[0],
                0,
            )
            self.assertGreater(
                db.execute("SELECT COUNT(*) FROM performance_summary_contributors WHERE entity_type = 'institution'").fetchone()[0],
                0,
            )
            self.assertIn("remove_diacritics 1", tables["authors_fts"])
            self.assertIn("aliases", tables["authors_fts"])
            self.assertIn("remove_diacritics 1", tables["institutions_fts"])
            self.assertIn("aliases", tables["institutions_fts"])
        finally:
            db.close()

    def test_cleared_orcids_clean_titles_display_names_and_diacritic_alias_search(self):
        test_credit.stage()
        with get_staging_connection() as conn:
            # 1. Paper title cleaning (HTML entities, markup, bracket scripts, TeX accents, trivial $X$).
            conn.execute(
                "UPDATE papers SET title = '<i>Schr\\\"odinger</i> &amp; CO[subscript 2] $N$ state' WHERE paper_id = 'P1'"
            )
            # 2. Cleared conflicting ORCIDs must not leak to served authors or adopt conflicting orcid_latin_name.
            conn.execute(
                "INSERT INTO authors (author_id, name, orcid, orcid_latin_name) "
                "VALUES ('A_SWAP', 'David Park', '0000-0001-0000-0101', 'Arthur C. Grant')"
            )
            conn.execute(
                "INSERT INTO authors (author_id, name, orcid, canonical_author_id) "
                "VALUES ('A_SWAP_CHILD', 'D. Park', '0000-0001-0000-0101', 'A_SWAP')"
            )
            conn.executemany(
                "INSERT INTO cleared_orcids (author_id, orcid, reason) VALUES (?, ?, 'conflicting')",
                [("A_SWAP", "0000-0001-0000-0101"), ("A_SWAP_CHILD", "0000-0001-0000-0101")],
            )
            # 3. Display-name normalization, mixed CJK+Latin stripping, and orcid_latin_name expansion.
            extra_authors = [
                ("A_CAPS", "MARCO ROSSI", None, None),
                ("A_LOW", "nadia karpov", None, None),
                ("A_COMMA", "Vogel, Jörg", None, None),
                ("A_SPACE", "Lucas  Martin Weber", None, None),
                ("A_HTML", "Marco Dall&apos;Orto", None, None),
                ("A_MIX", "李明 Li Ming", None, None),
                ("A_ORCID_INIT", "K. Weber", "0000-0001-0000-9999", "Klaus Weber"),
                ("A_KUHNE", "Lukas Kühne", None, None),
                ("A_PLO", "Jan Płoński", None, None),
                ("A_MUL", "Max Müller", None, None),
                ("A_NAMECHG", "Elena Brandt", "0000-0001-0000-7777", None),
            ]
            conn.executemany(
                "INSERT INTO authors (author_id, name, orcid, orcid_latin_name) VALUES (?, ?, ?, ?)",
                extra_authors,
            )
            # Merged records of A_NAMECHG: one with another surname (must stay out of the aliases), one with the same.
            conn.executemany(
                "INSERT INTO authors (author_id, name, canonical_author_id) VALUES (?, ?, ?)",
                [("A_NAMECHG_C1", "Elena Kessler", "A_NAMECHG"), ("A_NAMECHG_C2", "E. Brandt", "A_NAMECHG")],
            )
            # 4. Institutions with ROR dump aliases (MIT, NIST, Caltech, TU Delft, CU Boulder).
            extra_insts = [
                ("I_MIT", "Massachusetts Institute of Technology", "042nb2s44", "US"),
                ("I_NIST", "National Institute of Standards and Technology", "05xpvk416", "US"),
                ("I_CALTECH", "California Institute of Technology", "05dxps055", "US"),
                ("I_DELFT", "Delft University of Technology", "02e2c7k09", "NL"),
                ("I_CUB", "University of Colorado Boulder", "02ttsq026", "US"),
            ]
            conn.executemany(
                "INSERT INTO institutions (inst_id, display_name, ror, location_code) VALUES (?, ?, ?, ?)",
                extra_insts,
            )
            authorship_rows = [
                ("P1", "A_SWAP", "A_SWAP", "I_MIT"),
                ("P1", "A_CAPS", "A_CAPS", "I_MIT"),
                ("P1", "A_LOW", "A_LOW", "I_NIST"),
                ("P1", "A_COMMA", "A_COMMA", "I_CALTECH"),
                ("P1", "A_SPACE", "A_SPACE", "I_DELFT"),
                ("P1", "A_HTML", "A_HTML", "I_CUB"),
                ("P1", "A_MIX", "A_MIX", "I_MIT"),
                ("P1", "A_ORCID_INIT", "A_ORCID_INIT", "I_NIST"),
                ("P1", "A_KUHNE", "A_KUHNE", "I_DELFT"),
                ("P1", "A_PLO", "A_PLO", "I_CUB"),
                ("P1", "A_MUL", "A_MUL", "I_CALTECH"),
                ("P1", "A_NAMECHG", "A_NAMECHG", "I_NIST"),
            ]
            conn.executemany(
                "INSERT INTO authorships (paper_id, author_id, openalex_author_id, openalex_institution_id) "
                "VALUES (?, ?, ?, ?)",
                authorship_rows,
            )
            conn.commit()

        # Seed cached ORCID /record with other-names for A_ORCID_INIT (must appear in search_aliases & authors_fts)
        # and for A_SWAP (cleared ORCID -> must not leak other-names into search_aliases).
        import json
        from pipeline.clients import orcid_client
        with get_cache_connection() as cconn:
            cconn.execute("CREATE TABLE IF NOT EXISTS api_cache (url TEXT PRIMARY KEY, response TEXT)")
            cconn.executemany(
                "INSERT OR REPLACE INTO api_cache (url, response) VALUES (?, ?)",
                [
                    (
                        f"{orcid_client.ORCID_API_BASE}/0000-0001-0000-9999/record",
                        json.dumps({
                            "person": {
                                "other-names": {"other-name": [{"content": "K. A. Weber-Mueller"}]},
                            }
                        }),
                    ),
                    (
                        f"{orcid_client.ORCID_API_BASE}/0000-0001-0000-0101/record",
                        json.dumps({
                            "person": {
                                "other-names": {"other-name": [{"content": "Arthur Grant Alias"}]},
                            }
                        }),
                    ),
                    (
                        f"{orcid_client.ORCID_API_BASE}/0000-0001-0000-7777/record",
                        json.dumps({
                            "person": {
                                "other-names": {"other-name": [{"content": "Elena Hartmann"}, {"content": "E. Brandt-Hartmann"}]},
                            }
                        }),
                    ),
                ],
            )
            cconn.commit()

        ror_client.load_ror_dump_records([
            {"id": "https://ror.org/042nb2s44", "status": "active",
             "names": [{"value": "Massachusetts Institute of Technology", "types": ["ror_display"]},
                       {"value": "MIT", "types": ["acronym"]}]},
            {"id": "https://ror.org/05xpvk416", "status": "active",
             "names": [{"value": "National Institute of Standards and Technology", "types": ["ror_display"]},
                       {"value": "NIST", "types": ["acronym"]}]},
            {"id": "https://ror.org/05dxps055", "status": "active",
             "names": [{"value": "California Institute of Technology", "types": ["ror_display"]},
                       {"value": "Caltech", "types": ["alias"]}]},
            {"id": "https://ror.org/02e2c7k09", "status": "active",
             "names": [{"value": "Delft University of Technology", "types": ["ror_display"]},
                       {"value": "TU Delft", "types": ["alias"]}]},
            {"id": "https://ror.org/02ttsq026", "status": "active",
             "names": [{"value": "University of Colorado Boulder", "types": ["ror_display"]},
                       {"value": "CU-Boulder", "types": ["alias"]}]},
        ], source="test")

        db = test_credit.build()
        try:
            self.assertEqual(
                db.execute("SELECT title FROM paper_facts WHERE paper_id = 'P1'").fetchone()[0],
                "Schrödinger & CO2 N state",
            )
            # Cleared ORCID suppressed and conflicting orcid_latin_name ignored.
            swap_name, swap_orcid, swap_aliases = db.execute(
                "SELECT name, orcid, search_aliases FROM authors WHERE author_id = 'A_SWAP'"
            ).fetchone()
            self.assertEqual(swap_name, "David Park")
            self.assertIsNone(swap_orcid)
            self.assertNotIn("arthur", (swap_aliases or "").lower())

            # check_build must not flag the cleared child ORCID as dropped.
            with get_staging_connection() as staging:
                failures, notes = [], []
                check_build.check_data_quality(staging, db, load_scope(), failures, notes)
                self.assertEqual(failures, [])

            # Display-name cleanups.
            names = dict(db.execute("SELECT author_id, name FROM authors").fetchall())
            self.assertEqual(names["A_CAPS"], "Marco Rossi")
            self.assertEqual(names["A_LOW"], "Nadia Karpov")
            self.assertEqual(names["A_COMMA"], "Jörg Vogel")
            self.assertEqual(names["A_SPACE"], "Lucas Martin Weber")
            self.assertEqual(names["A_HTML"], "Marco Dall'Orto")
            self.assertEqual(names["A_MIX"], "Li Ming")
            self.assertEqual(names["A_ORCID_INIT"], "Klaus Weber")
            self.assertIn(
                "k. a. weber-mueller",
                (db.execute("SELECT search_aliases FROM authors WHERE author_id = 'A_ORCID_INIT'").fetchone()[0] or "").lower(),
            )
            self.assertNotIn("grant", (swap_aliases or "").lower())

            # Aliases keep names sharing the displayed family name and never link another surname to the person,
            # whether it comes from an ORCID other-name or from a merged record.
            namechg_aliases = (db.execute("SELECT search_aliases FROM authors WHERE author_id = 'A_NAMECHG'").fetchone()[0] or "").lower()
            self.assertIn("e. brandt", namechg_aliases)
            self.assertIn("e. brandt-hartmann", namechg_aliases)
            self.assertNotIn("elena hartmann", namechg_aliases)
            self.assertNotIn("kessler", namechg_aliases)
            kessler_hits = {r[0] for r in db.execute("SELECT author_id FROM authors_fts WHERE authors_fts MATCH ?", ('"Kessler"*',))}
            self.assertNotIn("A_NAMECHG", kessler_hits)

            # Diacritic & umlaut-digraph FTS queries.
            for query, expected_id in (
                ('"Kuhne"*', "A_KUHNE"),
                ('"Kuehne"*', "A_KUHNE"),
                ('"Kühne"*', "A_KUHNE"),
                ('"Plonski"*', "A_PLO"),
                ('"Płoński"*', "A_PLO"),
                ('"Muller"*', "A_MUL"),
                ('"Mueller"*', "A_MUL"),
                ('"Müller"*', "A_MUL"),
                ('"Weber"*', "A_ORCID_INIT"),
            ):
                hits = {r[0] for r in db.execute("SELECT author_id FROM authors_fts WHERE authors_fts MATCH ?", (query,))}
                self.assertIn(expected_id, hits, f"authors_fts failed for {query}")

            # Institution ROR acronyms/aliases in FTS + search_aliases.
            for query, expected_id in (
                ('"MIT"*', "I_MIT"),
                ('"NIST"*', "I_NIST"),
                ('"Caltech"*', "I_CALTECH"),
                ('"Delft"*', "I_DELFT"),
                ('"Boulder"*', "I_CUB"),
            ):
                hits = {r[0] for r in db.execute("SELECT inst_id FROM institutions_fts WHERE institutions_fts MATCH ?", (query,))}
                self.assertIn(expected_id, hits, f"institutions_fts failed for {query}")
            self.assertIn("tu delft", db.execute("SELECT search_aliases FROM institutions WHERE inst_id = 'I_DELFT'").fetchone()[0])
            self.assertIn("cu-boulder", db.execute("SELECT search_aliases FROM institutions WHERE inst_id = 'I_CUB'").fetchone()[0])
        finally:
            db.close()

    def test_search_alias_requires_the_displayed_family_name(self):
        from pipeline.scripts.build_canonical_facts import _shares_displayed_family as shares_family

        # Spelling, transliteration, ordering and compound variants of the displayed name are kept.
        for shown, candidate in (
            ("Klaus Weber", "K. A. Weber-Mueller"),
            ("I. P. Ivanov", "Иван Петрович Иванов"),
            ("Wei Zhang", "Zhang Wei"),
            ("Wei Wang", "W. Wang"),
            ("Jörg Vogel", "Vogel, Jörg"),
            ("Max Müller", "Max Mueller"),
            ("John Smith Jr.", "J. Smith"),
            ("Anna Kowalczyk", "Anna Kowalczik"),
            ("Wei Zhang", "张伟"),  # no Latin tokens to compare, so it cannot show a different family name
        ):
            self.assertTrue(shares_family(candidate, shown), f"{candidate!r} should stay an alias of {shown!r}")
        # Another family name is left out, in any script, and a shared given or middle name does not count.
        for shown, candidate in (
            ("Maria Smith", "Maria Jones"),
            ("Anna Maria Smith", "Maria Jones"),
            ("Maria Smith", "Мария Джонс"),
        ):
            self.assertFalse(shares_family(candidate, shown), f"{candidate!r} must not be an alias of {shown!r}")

    def test_build_geo_reads_offline_ror_bulk_dump_without_http(self):
        test_credit.stage()
        with get_staging_connection() as conn:
            conn.execute("UPDATE institutions SET ror = '02e2c7k09' WHERE inst_id = 'I1'")
            conn.commit()
        _env.fresh_cache()
        ror_client.load_ror_dump_records([
            {
                "id": "https://ror.org/02e2c7k09",
                "status": "active",
                "names": [{"value": "Institute X", "types": ["ror_display"]}],
                "locations": [{"geonames_details": {"country_code": "US", "lat": 42.36, "lng": -71.09, "name": "Cambridge"}}],
            }
        ], source="test")

        test_credit.build().close()
        with mock.patch.object(ror_client, "get_ror_profile") as mocked_http, \
             mock.patch("sys.argv", ["build_geo.py"]):
            build_geo.main()
            mocked_http.assert_not_called()

        conn = sqlite3.connect(f"file:{SERVE_TMP_PATH}?mode=ro", uri=True)
        try:
            row = conn.execute("SELECT inst_id, lat, lng, city, precision FROM institution_geo WHERE inst_id = 'I1'").fetchone()
            self.assertEqual(row, ("I1", 42.36, -71.09, "Cambridge", "city"))
            ddl = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='institution_geo'").fetchone()[0]
            self.assertIn("WITHOUT ROWID", ddl.upper())
        finally:
            conn.close()

    def test_build_geo_loads_curated_q_city_coordinates_from_aliases_json(self):
        # Every Q_* institution in data/institution_aliases.json must carry valid city-level coordinates.
        import json
        aliases_path = Path(__file__).resolve().parents[2] / "data/institution_aliases.json"
        raw = json.loads(aliases_path.read_text(encoding="utf-8"))["aliases"]
        curated = build_geo.load_curated_coords(aliases_path)
        from pipeline.stages.affiliations import alias_targets
        q_ids = {
            target["inst_id"]
            for entry in raw.values() if isinstance(entry, dict)
            for target in alias_targets(entry)
            if str(target.get("inst_id", "")).startswith("Q_")
        }
        self.assertGreaterEqual(len(q_ids), 20)
        for qid in sorted(q_ids):
            self.assertIn(qid, curated, f"Missing lat/lng city coords in institution_aliases.json for {qid}")
            lat, lng, city = curated[qid]
            self.assertTrue(-90 <= lat <= 90 and -180 <= lng <= 180)
            self.assertTrue(city)

        # End-to-end build_geo places Q_QCTRL & Q_KIPU_QUANTUM at city precision without HTTP.
        test_credit.stage()
        with get_staging_connection() as conn:
            conn.executemany(
                "INSERT INTO institutions (inst_id, display_name, location_code) VALUES (?, ?, ?)",
                [
                    ("Q_QCTRL", "Q-CTRL", "AU"),
                    ("Q_KIPU_QUANTUM", "Kipu Quantum", "DE"),
                ],
            )
            conn.executemany(
                "INSERT INTO authorships (paper_id, author_id, openalex_author_id, openalex_institution_id) VALUES (?, ?, ?, ?)",
                [("P1", "A", "A", "Q_QCTRL"), ("P1", "B", "B", "Q_KIPU_QUANTUM")],
            )
            conn.commit()
        test_credit.build().close()
        import os
        with mock.patch.dict(os.environ, {"INSTITUTION_ALIASES_PATH": str(aliases_path)}), \
             mock.patch("sys.argv", ["build_geo.py", "--cache-only"]):
            build_geo.main()
        conn = sqlite3.connect(f"file:{SERVE_TMP_PATH}?mode=ro", uri=True)
        try:
            rows = dict(conn.execute(
                "SELECT inst_id, city || '|' || precision FROM institution_geo WHERE inst_id IN ('Q_QCTRL', 'Q_KIPU_QUANTUM')"
            ).fetchall())
            self.assertEqual(rows, {"Q_QCTRL": "Sydney|city", "Q_KIPU_QUANTUM": "Berlin|city"})
        finally:
            conn.close()

    def test_compaction_vacuums_and_preserves_analyze_stats(self):
        with tempfile.TemporaryDirectory(prefix="qatalogue-vacuum-") as td:
            db_path = Path(td) / "serve.db.tmp"
            conn = sqlite3.connect(db_path)
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("CREATE TABLE big (id INTEGER PRIMARY KEY, payload TEXT)")
            conn.executemany("INSERT INTO big VALUES (?, ?)", [(i, "x" * 2000) for i in range(500)])
            conn.execute("DELETE FROM big WHERE id >= 10")
            conn.commit()
            conn.close()
            size_before = db_path.stat().st_size

            publish.compact_database(str(db_path))
            size_after = db_path.stat().st_size
            self.assertLess(size_after, size_before // 2)
            conn = sqlite3.connect(db_path)
            try:
                self.assertEqual(conn.execute("PRAGMA journal_mode").fetchone()[0], "delete")
                self.assertGreater(conn.execute("SELECT COUNT(*) FROM sqlite_stat1").fetchone()[0], 0)
            finally:
                conn.close()

    def test_compaction_runs_vacuum_before_analyze(self):
        executed: list[str] = []

        class RecordingConn:
            def execute(self, sql):
                executed.append(sql.strip())
                m = mock.MagicMock()
                m.fetchone.return_value = ("delete",)
                return m

            def close(self):
                pass

        with mock.patch.object(publish.sqlite3, "connect", return_value=RecordingConn()):
            publish.compact_database("/tmp/fake.db")
        self.assertLess(executed.index("VACUUM"), executed.index("ANALYZE"))
        self.assertLess(executed.index("ANALYZE"), executed.index("PRAGMA optimize"))

    def test_spherical_geometric_median_handles_antimeridian_outliers_and_coincidence(self):
        # 1. Antimeridian crossing: +179 and -179 must land at +/-180 (not 0).
        lat, lng = build_geo.spherical_geometric_median([(0.0, 179.0), (0.0, -179.0)])
        self.assertAlmostEqual(lat, 0.0, delta=1e-5)
        self.assertAlmostEqual(abs(lng), 180.0, delta=1e-5)

        # 2. Outlier resistance: 10 Paris institutions + 1 Reunion Island outlier stays in mainland France.
        paris_pts = [(48.85 + 0.01 * (i - 5), 2.35 + 0.01 * ((i % 3) - 1)) for i in range(10)]
        reunion = (-21.115, 55.536)
        lat_med, lng_med = build_geo.spherical_geometric_median(paris_pts + [reunion])
        self.assertAlmostEqual(lat_med, 48.85, delta=0.15)
        self.assertAlmostEqual(lng_med, 2.35, delta=0.15)

        # 3. Exact coincidence on collinear equator points -> locks onto middle point (0, 10).
        lat_col, lng_col = build_geo.spherical_geometric_median([(0.0, 0.0), (0.0, 10.0), (0.0, 80.0)])
        self.assertAlmostEqual(lat_col, 0.0, delta=1e-5)
        self.assertAlmostEqual(lng_col, 10.0, delta=1e-5)


class CheckBuildGuardsTests(unittest.TestCase):
    def test_year_table_counts_recovered_affiliations_and_crossref_abstracts(self):
        test_credit.stage()
        with get_staging_connection() as conn:
            conn.execute("INSERT INTO paper_text (paper_id, abstract_crossref) VALUES ('P3', 'Recovered Crossref abstract')")
            # Author B has 2 institution rows on P1 -> deduplicated per (paper_id, author_id) for ORCID share.
            # Author A has a real ORCID; Author B has a cleared conflicting ORCID -> must not count toward ORCID share.
            conn.execute("UPDATE authors SET orcid = '0000-0001-1111-1111' WHERE author_id = 'A'")
            conn.execute("UPDATE authors SET orcid = '0000-0002-2222-2222' WHERE author_id = 'B'")
            conn.execute("INSERT INTO cleared_orcids VALUES ('B', '0000-0002-2222-2222', 'conflicting')")
            conn.commit()
        test_credit.build().close()
        with get_staging_connection() as staging:
            rows = check_build.year_table(staging, SERVE_TMP_PATH)
        # On P3 (2023): C had openalex_institution_id=NULL but recovered_affiliations gave I4; P had I1 -> 100%.
        self.assertAlmostEqual(rows[2023]["institution"], 100.0)
        self.assertAlmostEqual(rows[2023]["abstract"], 100.0)
        # On 2024 (P1: A, B, C; P2: A, A2, C -> 6 distinct (paper, author) pairs; only A on P1 & P2 = 2/6 = 33.33%).
        self.assertAlmostEqual(rows[2024]["orcid"], 100.0 * 2 / 6, places=4)

    def test_check_data_quality_passes_clean_build_and_catches_regressions(self):
        test_credit.stage()
        test_credit.build().close()
        scope = load_scope()

        # Clean build passes with 0 failures.
        with get_staging_connection() as staging, sqlite3.connect(f"file:{SERVE_TMP_PATH}?mode=ro", uri=True) as serve:
            failures, notes = [], []
            check_build.check_data_quality(staging, serve, scope, failures, notes)
            self.assertEqual(failures, [])

        # Inject regressions into a copy of serve.db.tmp and staging.db and verify each guard fires.
        with tempfile.TemporaryDirectory(prefix="qatalogue-guard-") as td:
            bad_serve_path = Path(td) / "bad_serve.db"
            shutil.copy2(SERVE_TMP_PATH, bad_serve_path)
            with sqlite3.connect(bad_serve_path) as sconn:
                sconn.execute("INSERT INTO authors (author_id, name, is_placeholder) VALUES ('A_GHOST', 'Ghost', 0)")
                sconn.execute("INSERT INTO authors (author_id, name, is_placeholder) VALUES ('A_DIRTY', 'Dall&apos;Orto', 0)")
                sconn.execute("INSERT INTO authors (author_id, name, is_placeholder, search_aliases) VALUES ('A_MANGLED', '. Weber', 0, 'leak@example.edu')")
                sconn.execute("INSERT INTO author_paper_facts VALUES ('A_DIRTY', 'P1', 1, 1.0, 1)")
                sconn.execute("INSERT INTO author_paper_facts VALUES ('A_MANGLED', 'P1', 1, 1.0, 1)")
                sconn.execute("INSERT INTO institutions (inst_id, display_name) VALUES ('I_GHOST', 'Ghost Inst')")
                sconn.execute("INSERT INTO paper_facts (paper_id, title, year, venue_id, total_authors) VALUES ('P_JST', '【JST・京大機械翻訳】テスト', 2024, ?, 1)", (test_credit.VENUE,))
                sconn.execute("INSERT INTO paper_facts (paper_id, title, year, venue_id, total_authors) VALUES ('P_ERR', 'Publisher’s Note: Corrected title', 2024, ?, 1)", (test_credit.VENUE,))
                sconn.execute("INSERT INTO paper_facts (paper_id, title, year, venue_id, total_authors) VALUES ('P_ZERO', 'Zero authors paper', 2024, ?, 0)", (test_credit.VENUE,))
                sconn.execute("INSERT INTO paper_facts (paper_id, title, year, venue_id, total_authors) VALUES ('P_MARKUP', 'CO[subscript 2] &amp; H2O', 2024, ?, 1)", (test_credit.VENUE,))
                sconn.execute("INSERT INTO paper_facts (paper_id, title, year, venue_id, total_authors) VALUES ('P_TEX', 'Complexity of $${{\\mathsf{QMA}}}_1$$', 2024, ?, 1)", (test_credit.VENUE,))
                sconn.execute("UPDATE institutions SET display_name = 'CNRS@CREATE Ltd' WHERE inst_id = 'I1'")
                sconn.execute("UPDATE author_institution_paper_facts SET location_code = 'GB' WHERE author_id = 'A' AND institution_id = 'I1' AND paper_id = 'P1'")
                # Downgrade authors_fts to omit remove_diacritics 1.
                sconn.execute("DROP TABLE authors_fts")
                sconn.execute("CREATE VIRTUAL TABLE authors_fts USING fts5(author_id UNINDEXED, name, orcid, tokenize='trigram')")
                sconn.commit()
            with get_staging_connection() as staging:
                staging.execute("INSERT INTO authors (author_id, name, canonical_author_id) VALUES ('A_REAL', 'Real', 'NO_ID_BAD')")
                staging.execute("INSERT INTO authors (author_id, name, orcid, canonical_author_id) VALUES ('A_CHILD', 'Child', '0000-0001-9999-8888', 'B')")
                staging.execute("INSERT INTO cleared_orcids (author_id, orcid, reason) VALUES ('A_REAL', '0000-0000-0000-0001', 'conflicting')")
                staging.execute("INSERT INTO paper_classes (paper_id, kind, is_research, reason) VALUES ('P_RW', 'erratum', 0, 'Retraction Watch (Retraction)')")
                staging.execute("INSERT INTO paper_text (paper_id, canonical_doi) VALUES ('P1', '10.1103/prxquantum.1.010101')")
                staging.commit()
                with sqlite3.connect(f"file:{bad_serve_path}?mode=ro", uri=True) as bad_serve:
                    failures, notes = [], []
                    check_build.check_data_quality(staging, bad_serve, scope, failures, notes)
        joined = "\n".join(failures)
        notes_joined = "\n".join(notes)
        self.assertIn("orphan author", joined)
        self.assertIn("orphan institution", joined)
        self.assertIn("NO_ID_*", joined)
        self.assertIn("dropped a unique child ORCID", joined)
        self.assertIn("JST/NIST stub", joined)
        self.assertIn("Publisher's Note", joined)
        self.assertIn("total_authors = 0 or NULL", joined)
        self.assertIn("paper_facts.title", joined)
        self.assertIn("raw $$...$$ or TeX", joined)
        self.assertIn("authors.name", joined)
        self.assertIn("malformed leading-dot initials", joined)
        self.assertIn("location_code mismatched", joined)
        self.assertIn("email address leak", joined)
        self.assertIn("1 served author/institution value(s) contain an email address leak", joined)
        self.assertNotIn("leak@example.edu", joined)
        self.assertIn("remove_diacritics 1", joined)
        self.assertIn("cleared_orcids", notes_joined)
        self.assertIn("Retraction Watch", notes_joined)
        self.assertIn("DataCite", notes_joined)

    def test_mathematical_invariants_summary_parity_embedding_health_and_statistical_drift(self):
        import numpy as np
        from pipeline.core import embedding
        from pipeline.core.publish import PUBLIC_DIR
        from pipeline.scripts import build_search_index

        test_credit.stage()
        cfg = embedding.load_config()
        model = embedding.model_id(cfg)
        dim = cfg["dim"]
        rng = np.random.default_rng(123)
        with get_staging_connection() as conn:
            conn.execute("""CREATE TABLE IF NOT EXISTS paper_embeddings (
                paper_id TEXT PRIMARY KEY, model TEXT NOT NULL, text_hash TEXT NOT NULL, dim INTEGER NOT NULL, vec BLOB NOT NULL
            )""")
            for pid in ("P1", "P2", "P3"):
                v = rng.normal(0.0, 1.0, size=dim).astype(np.float32)
                v /= np.linalg.norm(v)
                conn.execute("INSERT INTO paper_embeddings VALUES (?, ?, ?, ?, ?)", (pid, model, "h", dim, v.astype("<f4").tobytes()))
            conn.commit()
        test_credit.build().close()
        build_search_index.main()

        # 1. Clean build passes every mathematical and integrity check.
        with sqlite3.connect(f"file:{SERVE_TMP_PATH}?mode=ro", uri=True) as serve:
            failures, notes = [], []
            check_build.check_credit_conservation(serve, failures, notes)
            check_build.check_referential_integrity(serve, failures, notes)
            check_build.check_summary_parity(serve, failures, notes, public_dir=PUBLIC_DIR)
            check_build.check_embedding_health(serve, failures, notes)
            check_build.check_statistical_drift(serve, serve, False, failures, notes)
            self.assertEqual(failures, [], f"unexpected failures on clean build: {failures}")
            notes_joined = "\n".join(notes)
            self.assertIn("unaffiliated_credit_share=", notes_joined)
            self.assertIn("transform=center_fwht128_v1", notes_joined)
            self.assertIn("Build-over-build drift:", notes_joined)

        # 2. Exact drift statistic properties.
        self.assertAlmostEqual(check_build.jensen_shannon_bits({"a": 5, "b": 5}, {"a": 5, "b": 5}), 0.0, places=9)
        self.assertAlmostEqual(check_build.jensen_shannon_bits({"a": 10}, {"b": 10}), 1.0, places=9)
        self.assertAlmostEqual(check_build.population_stability_index({"a": 5, "b": 5}, {"a": 5, "b": 5}), 0.0, places=9)
        self.assertAlmostEqual(check_build.kendall_tau_b(["A", "B", "C", "D"], ["A", "B", "C", "D"]), 1.0, places=9)
        self.assertAlmostEqual(check_build.kendall_tau_b(["A", "B", "C", "D"], ["D", "C", "B", "A"]), -1.0, places=9)
        self.assertLess(check_build.kendall_tau_b(["A", "B", "C"], ["X", "Y", "Z"]), 0.0)

        # 3. Corrupted serve copy triggers every mathematical / integrity / embedding guard.
        with tempfile.TemporaryDirectory(prefix="qatalogue-invariants-") as td:
            bad_path = Path(td) / "bad.db"
            shutil.copy2(SERVE_TMP_PATH, bad_path)
            bad_public = Path(td) / "public"
            shutil.copytree(PUBLIC_DIR, bad_public)
            stale_inst = bad_public / "default-institutions.json.gz.tmp"
            with gzip.open(stale_inst, "rt", encoding="utf-8") as fh:
                stale_payload = json.load(fh)
            stale_payload["metadata"].pop("metric_mode", None)
            with gzip.open(stale_inst, "wt", encoding="utf-8") as fh:
                json.dump(stale_payload, fh)
            with sqlite3.connect(bad_path) as sconn:
                sconn.execute("UPDATE author_paper_facts SET fractional_share = 0.99 WHERE author_id = 'A' AND paper_id = 'P1'")
                sconn.execute("UPDATE author_institution_paper_facts SET adjusted_fractional_share = 0.99 WHERE author_id = 'A' AND paper_id = 'P1'")
                sconn.execute("INSERT INTO paper_topics VALUES ('P_DANGLING', 't1')")
                sconn.execute("UPDATE performance_summary SET total_fractional_score = 999.0 WHERE entity_type = 'institution' AND entity_id = 'I1' AND year = 2024")
                sconn.execute("UPDATE paper_index SET vec_scale = 0.0 WHERE paper_id = 'P1'")
                sconn.execute("UPDATE paper_index SET vec = X'0102' WHERE paper_id = 'P2'")
                sconn.execute("UPDATE paper_index_meta SET value = 'not-base64!!!' WHERE key = 'vec_mean'")
                sconn.commit()
            with sqlite3.connect(f"file:{bad_path}?mode=ro", uri=True) as bad:
                failures, notes = [], []
                check_build.check_credit_conservation(bad, failures, notes)
                check_build.check_referential_integrity(bad, failures, notes)
                check_build.check_summary_parity(bad, failures, notes, public_dir=str(bad_public))
                check_build.check_embedding_health(bad, failures, notes)
            joined = "\n".join(failures)
            self.assertIn("Paper credit conservation violated", joined)
            self.assertIn("Author-institution credit conservation violated", joined)
            self.assertIn("dangling row(s) in paper_topics.paper_id", joined)
            self.assertIn("performance_summary score parity mismatch", joined)
            self.assertIn("default-institutions metadata.metric_mode mismatch", joined)
            self.assertIn("non-finite or non-positive vec_scale", joined)
            self.assertIn("byte length != dim", joined)
            self.assertIn("vec_mean", joined)

        # 4. Statistical drift gate fails on severe venue/rank collapse when live_papers >= 50 and --allow-shrink is False.
        with sqlite3.connect(":memory:") as live_db, sqlite3.connect(":memory:") as new_db:
            for db, venue, reverse in ((live_db, "V_OLD", False), (new_db, "V_NEW", True)):
                db.executescript("""
                    CREATE TABLE paper_facts (paper_id TEXT PRIMARY KEY, year INTEGER, venue_id TEXT);
                    CREATE TABLE performance_summary (entity_type TEXT, entity_id TEXT, total_fractional_score REAL);
                """)
                db.executemany("INSERT INTO paper_facts VALUES (?, 2024, ?)", [(f"P{i}", venue) for i in range(60)])
                ids = [f"I{i:02d}" for i in range(25)]
                scores = [float(25 - i) for i in range(25)]
                if reverse:
                    scores = list(reversed(scores))
                db.executemany(
                    "INSERT INTO performance_summary VALUES ('institution', ?, ?)",
                    list(zip(ids, scores)),
                )
            failures, notes = [], []
            check_build.check_statistical_drift(live_db, new_db, False, failures, notes)
            joined = "\n".join(failures)
            self.assertIn("Statistical drift gate failed for venues", joined)
            self.assertIn("Rank stability gate failed for top-100 institutions", joined)
            # With --allow-shrink, drift is logged as notes rather than failing.
            allowed_failures, allowed_notes = [], []
            check_build.check_statistical_drift(live_db, new_db, True, allowed_failures, allowed_notes)
            self.assertEqual(allowed_failures, [])
            self.assertTrue(any("Build-over-build drift:" in n for n in allowed_notes))

    def test_paper_scope_excludes_out_of_scope_papers_and_check_paper_scope_enforces_invariants(self):
        test_credit.stage()
        with get_staging_connection() as conn:
            # Add an out-of-scope paper P_OOS (research=1, in_scope=0) -> must not be served.
            conn.execute(
                "INSERT INTO papers (paper_id, title, year, venue_id, venue_name, total_authors) "
                "VALUES ('P_OOS', 'Perovskite Solar Cell', 2024, ?, 'PRX Quantum', 1)",
                (test_credit.VENUE,),
            )
            conn.execute(
                "INSERT INTO authorships (paper_id, author_id, openalex_author_id, openalex_institution_id) "
                "VALUES ('P_OOS', 'A', 'A', 'I1')"
            )
            conn.execute("INSERT INTO paper_classes VALUES ('P_OOS', 'research', 1, '')")
            conn.execute("INSERT INTO paper_scope VALUES ('P_OOS', 0, 0.04, 'model:out_of_scope')")
            conn.commit()

        db = test_credit.build()
        try:
            served_ids = {r[0] for r in db.execute("SELECT paper_id FROM paper_facts")}
            self.assertNotIn("P_OOS", served_ids)
            self.assertIn("P1", served_ids)

            scope = load_scope()
            with get_staging_connection() as staging:
                # 1. Clean build passes check_paper_scope (test scope marks VENUE as requires_topic_filter=True).
                f_ok, n_ok = [], []
                check_build.check_paper_scope(staging, db, scope, f_ok, n_ok)
                self.assertEqual(f_ok, [])
                self.assertTrue(any("QIST scope gate:" in n for n in n_ok))

                # 2. If VENUE were a dedicated QIST venue, model exclusion without override must fail.
                from pipeline.core.scope import Scope, Venue
                ded_scope = Scope(
                    scope.start_year,
                    scope.end_year,
                    (Venue(test_credit.VENUE, "PRX Quantum", False),),
                    scope.corpus_topics,
                )
                f_ded, _ = [], []
                check_build.check_paper_scope(staging, db, ded_scope, f_ded, [])
                self.assertTrue(any("dedicated QIST venue" in msg for msg in f_ded), f_ded)

                # 3. Manual override exclusion on a dedicated QIST venue is permitted.
                staging.execute("UPDATE paper_scope SET reason = 'override: not QIST' WHERE paper_id = 'P_OOS'")
                staging.commit()
                f_ov, _ = [], []
                check_build.check_paper_scope(staging, db, ded_scope, f_ov, [])
                self.assertEqual(f_ov, [])

                # 4. If an in_scope=0 paper leaks into serve.paper_facts, check_paper_scope fails.
                staging.execute("UPDATE paper_scope SET in_scope = 0, reason = 'model:out_of_scope' WHERE paper_id = 'P1'")
                staging.commit()
                f_leak, _ = [], []
                check_build.check_paper_scope(staging, db, scope, f_leak, [])
                self.assertTrue(any("leaked into serve.paper_facts" in msg for msg in f_leak), f_leak)
        finally:
            db.close()


if __name__ == "__main__":
    unittest.main()
