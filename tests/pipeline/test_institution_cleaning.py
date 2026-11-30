import json
import unittest
from unittest import mock

import _env
from pipeline.clients import ror_client
from pipeline.core import institutions
from pipeline.core.institutions import (
    detect_all_location_hints,
    detect_location_hint,
    org_types_compatible,
    raw_string_mentions_location,
    same_institution_name,
)
from pipeline.db.connection import get_staging_connection
from pipeline.stages import apply_merges, institution_clustering, ror_enrichment, ror_gravity
from pipeline.stages.affiliations import quarantine_exploded_affiliations, recover_affiliations
import test_credit


class InstitutionNameAndLocationGuards(unittest.TestCase):
    def test_org_type_compatibility_blocks_inrs_cnrs_and_constructor_false_positives(self):
        self.assertFalse(org_types_compatible(
            "Institut National de la Recherche Scientifique",
            "Centre National de la Recherche Scientifique",
        ))
        self.assertFalse(same_institution_name(
            "Institut National de la Recherche Scientifique",
            "Centre National de la Recherche Scientifique",
            allow_suffix=True,
        ))
        self.assertFalse(same_institution_name("Constructor Institute", "Constructor University", allow_suffix=True))
        self.assertFalse(same_institution_name("Constructor Institute", "Constructor University - Bremen", allow_suffix=True))

        # True cross-location twins and multilingual equivalents remain matched.
        self.assertTrue(same_institution_name("Northeastern University", "Northeastern University", allow_suffix=True))
        self.assertTrue(same_institution_name("Institute of Mathematical Sciences", "Institute of Mathematical Sciences"))
        self.assertTrue(same_institution_name("National University of Science and Technology", "National University of Science and Technology"))
        self.assertTrue(same_institution_name("Universität Zürich", "University of Zurich"))
        self.assertTrue(same_institution_name("Delft University of Technology", "Technische Universiteit Delft"))
        self.assertTrue(same_institution_name("Universidad Politécnica de Madrid", "Polytechnic University of Madrid"))

        # Distinct State / Technology / Science / Polytechnic / Hospital / Academy / College universities never collide.
        for a, b in (
            ("University of Michigan", "Michigan State University"),
            ("University of Washington", "Washington State University"),
            ("University of Pennsylvania", "Pennsylvania State University"),
            ("University of Nottingham", "Nottingham Trent University"),
            ("Wuhan University", "Wuhan University of Science and Technology"),
            ("Zhejiang University", "Zhejiang University of Technology"),
            ("Zhejiang University of Technology", "Zhejiang University of Science and Technology"),
            ("City College of New York", "New York City College of Technology"),
            ("University of Copenhagen", "Copenhagen University Hospital"),
            ("Boston University", "Boston University Academy"),
            ("University College London", "University of London"),
            ("The University of Tokyo", "Tokyo University of Science"),
            ("University of Milan", "Polytechnic University of Milan"),
        ):
            self.assertFalse(same_institution_name(a, b), f"Unexpected collision: {a!r} vs {b!r}")
            self.assertFalse(same_institution_name(a, b, allow_suffix=True), f"Unexpected suffix collision: {a!r} vs {b!r}")

    def test_location_hint_and_raw_location_confirmation(self):
        self.assertEqual(detect_location_hint("Department of Physics, MIT, Cambridge, MA, USA"), "US")
        self.assertEqual(detect_location_hint("Department of Physics, University of Oxford, Oxford, UK"), "GB")
        self.assertEqual(detect_location_hint("INRS, Varennes, Québec, Canada"), "CA")
        self.assertEqual(detect_location_hint("University of New Mexico, Albuquerque, NM, USA"), "US")
        # Trailing emails and CLDR initialisms.
        self.assertEqual(detect_location_hint("Department of Physics, MIT, Cambridge, MA, USA. author@mit.edu"), "US")
        self.assertEqual(detect_location_hint("Technology Innovation Institute, Abu Dhabi, UAE"), "AE")
        # Unlearned postal prefixes and subdivisions do not produce hints.
        self.assertIsNone(detect_location_hint("Example Institute, QM 80333 Example City"))
        self.assertIsNone(detect_location_hint("Example University, QN 69978"))
        # Corpus-learned postal-prefix and subdivision fallbacks.
        with mock.patch.dict(
            "pipeline.core.institutions._corpus_postal_prefixes",
            {("QP", "20"): "XA", ("QR", "94"): "XA", ("QSS", "20"): "XB"},
            clear=True,
        ), mock.patch.dict(
            "pipeline.core.institutions._corpus_subdivisions",
            {"north province": "XA", "east province": "XA", "lake region": "XB"},
            clear=True,
        ):
            self.assertEqual(detect_location_hint("Example University, Example City, QP 20742"), "XA")
            self.assertEqual(detect_location_hint("Department of Physics, Example Institute, Example City, QR 94720-7300"), "XA")
            self.assertEqual(detect_location_hint("Example Institute, Example City, QSS 2052"), "XB")
            self.assertEqual(detect_location_hint("Example University, Example City, North Province"), "XA")
            self.assertEqual(detect_location_hint("Example University, Example City, East Province"), "XA")
            self.assertEqual(detect_location_hint("Example Institute, Example City, Lake Region"), "XB")
            self.assertIsNone(detect_location_hint("Example Institute, QM 80333 Example City"))
            self.assertIsNone(detect_location_hint("Example University, QN 69978"))
        self.assertEqual(
            detect_all_location_hints(
                "Institute for Theoretical Physics, ETH Zurich, 8093 Zurich, Switzerland and "
                "Leibniz Universität Hannover, Appelstraße 2, 30167 Hannover, Germany"
            ),
            {"CH", "DE"},
        )
        # Shared city name "Cambridge" must not confirm GB when string explicitly says USA.
        self.assertFalse(raw_string_mentions_location("MIT, Cambridge, MA, USA", "GB", "Cambridge", other_city="Cambridge"))
        self.assertTrue(raw_string_mentions_location("Constructor Institute, Schaffhausen", "CH", "Schaffhausen", other_city="Bremen"))
        self.assertTrue(raw_string_mentions_location("University of the West Indies, Kingston, Jamaica", "JM", "Kingston", other_city="Port of Spain"))


    def test_location_hint_segment_and_substring_matching(self):
        table = {"alpha": "XA", "beta": "XB", "gamma": "XC", "west gamma": "XA"}
        with mock.patch("pipeline.core.institutions._location_name_map", return_value=table), \
                mock.patch.object(institutions, "_corpus_absent_names", frozenset({"north beta"})):
            # Trailing segment takes precedence; detect_all_location_hints surfaces every named location.
            self.assertEqual(detect_location_hint("Dept of Physics, Alpha, Beta"), "XB")
            self.assertEqual(detect_all_location_hints("Dept of Physics, Alpha, Beta"), {"XA", "XB"})
            self.assertEqual(detect_location_hint("Beta"), "XB")
            self.assertEqual(detect_location_hint("Dept of Physics, Gamma"), "XC")
            # Whole-string fallback returns None when multiple locations appear.
            self.assertIsNone(detect_location_hint("Regional Center of Alpha-Beta Area"))
            self.assertEqual(detect_all_location_hints("Regional Center of Alpha-Beta Area"), {"XA", "XB"})
            # Absent names mask shorter names inside them.
            self.assertIsNone(detect_location_hint("Dept of Physics, North Beta"))
            self.assertEqual(detect_all_location_hints("Dept of Physics, North Beta"), set())
            self.assertEqual(detect_location_hint("Dept of Physics, Beta"), "XB")
            # Longer known place names take precedence over shorter substrings.
            self.assertEqual(detect_location_hint("Dept of Physics, West Gamma"), "XA")
            self.assertEqual(detect_location_hint("West Gamma University"), "XA")
            self.assertEqual(detect_location_hint("Gamma University"), "XC")


class RorGravityGuardTests(unittest.TestCase):
    def setUp(self):
        _env.fresh_staging()

    def test_ror_gravity_refuses_when_raw_affiliation_confirms_merge_location_but_fixes_true_twin(self):
        with get_staging_connection() as conn:
            conn.executemany(
                "INSERT INTO authors (author_id, name) VALUES (?, ?)",
                [("A_TRUE", "Wei Zhang"), ("A_REAL_MOVE", "Jane Doe")],
            )
            conn.executemany(
                "INSERT INTO institutions (inst_id, ror, display_name, location_code) VALUES (?, ?, ?, ?)",
                [
                    ("I_NEU_CN", "03awzbc87", "Northeastern University", "CN"),
                    ("I_NEU_US", "04t5xt781", "Northeastern University", "US"),
                    ("I_UWI_TT", "00uwitt01", "University of the West Indies", "TT"),
                    ("I_UWI_JM", "00uwijm02", "University of the West Indies", "JM"),
                ],
            )
            # A_TRUE: 3 papers at NEU CN, 1 paper mistakenly tagged NEU US even though raw string says Shenyang, China.
            for k in range(3):
                conn.execute(
                    "INSERT INTO authorships (paper_id, author_id, raw_affiliation_string, openalex_institution_id) VALUES (?, ?, ?, ?)",
                    (f"P_CN_{k}", "A_TRUE", "Northeastern University, Shenyang, China", "I_NEU_CN"),
                )
            conn.execute(
                "INSERT INTO authorships (paper_id, author_id, raw_affiliation_string, openalex_institution_id) VALUES (?, ?, ?, ?)",
                ("P_BAD", "A_TRUE", "Northeastern University, Shenyang 110819, China", "I_NEU_US"),
            )
            # A_REAL_MOVE: 3 papers at UWI Trinidad, 1 paper genuinely in Jamaica (raw string prints Kingston, Jamaica).
            for k in range(3):
                conn.execute(
                    "INSERT INTO authorships (paper_id, author_id, raw_affiliation_string, openalex_institution_id) VALUES (?, ?, ?, ?)",
                    (f"P_TT_{k}", "A_REAL_MOVE", "University of the West Indies, St. Augustine, Trinidad", "I_UWI_TT"),
                )
            conn.execute(
                "INSERT INTO authorships (paper_id, author_id, raw_affiliation_string, openalex_institution_id) VALUES (?, ?, ?, ?)",
                ("P_JM_1", "A_REAL_MOVE", "University of the West Indies, Mona, Kingston, Jamaica", "I_UWI_JM"),
            )
            conn.commit()

        profiles = {
            "03awzbc87": {"id": "https://ror.org/03awzbc87", "locations": [{"geonames_details": {"country_code": "CN", "lat": 41.76, "lng": 123.42, "name": "Shenyang"}}], "relationships": []},
            "04t5xt781": {"id": "https://ror.org/04t5xt781", "locations": [{"geonames_details": {"country_code": "US", "lat": 42.34, "lng": -71.09, "name": "Boston"}}], "relationships": []},
            "00uwitt01": {"id": "https://ror.org/00uwitt01", "locations": [{"geonames_details": {"country_code": "TT", "lat": 10.64, "lng": -61.40, "name": "St. Augustine"}}], "relationships": []},
            "00uwijm02": {"id": "https://ror.org/00uwijm02", "locations": [{"geonames_details": {"country_code": "JM", "lat": 18.00, "lng": -76.75, "name": "Kingston"}}], "relationships": []},
        }
        with mock.patch.object(ror_gravity, "get_ror_profile", side_effect=lambda r: profiles.get(r)):
            merges = ror_gravity.run_ror_phases()
        self.assertEqual(merges, [("A_TRUE", "I_NEU_US", "I_NEU_CN")])

    def test_post_author_merge_ror_gravity_updates_merged_child_author_rows(self):
        with get_staging_connection() as conn:
            conn.executemany(
                "INSERT INTO authors (author_id, name, canonical_author_id) VALUES (?, ?, ?)",
                [("A_MAIN", "Wei Zhang", None), ("A_CHILD", "W. Zhang", None)],
            )
            conn.executemany(
                "INSERT INTO institutions (inst_id, ror, display_name, location_code) VALUES (?, ?, ?, ?)",
                [
                    ("I_NEU_CN", "03awzbc87", "Northeastern University", "CN"),
                    ("I_NEU_US", "04t5xt781", "Northeastern University", "US"),
                ],
            )
            for k in range(3):
                conn.execute(
                    "INSERT INTO authorships (paper_id, author_id, raw_affiliation_string, openalex_institution_id) VALUES (?, ?, ?, ?)",
                    (f"P_CN_{k}", "A_MAIN", "Northeastern University, Shenyang, China", "I_NEU_CN"),
                )
            conn.execute(
                "INSERT INTO authorships (paper_id, author_id, raw_affiliation_string, openalex_institution_id) VALUES (?, ?, ?, ?)",
                ("P_BAD", "A_CHILD", "Northeastern University, Shenyang 110819, China", "I_NEU_US"),
            )
            conn.commit()

        profiles = {
            "03awzbc87": {"id": "https://ror.org/03awzbc87", "locations": [{"geonames_details": {"country_code": "CN", "lat": 41.76, "lng": 123.42, "name": "Shenyang"}}], "relationships": []},
            "04t5xt781": {"id": "https://ror.org/04t5xt781", "locations": [{"geonames_details": {"country_code": "US", "lat": 42.34, "lng": -71.09, "name": "Boston"}}], "relationships": []},
        }
        # Before author merge: histories are split, so gravity finds 0 corrections.
        with mock.patch.object(ror_gravity, "get_ror_profile", side_effect=lambda r: profiles.get(r)):
            self.assertEqual(ror_gravity.run_ror_phases(), [])

        # After author merge: canonical history combines A_MAIN + A_CHILD and updates A_CHILD's authorship row.
        apply_merges.apply_author_merges({"A_CHILD": "A_MAIN"})
        with mock.patch.object(ror_gravity, "get_ror_profile", side_effect=lambda r: profiles.get(r)):
            post_merges = ror_gravity.run_ror_phases()
        self.assertEqual(post_merges, [("A_MAIN", "I_NEU_US", "I_NEU_CN")])
        apply_merges.apply_author_inst_merges(post_merges)
        with get_staging_connection() as conn:
            got = conn.execute(
                "SELECT corrected_institution_id FROM authorships WHERE paper_id = 'P_BAD' AND author_id = 'A_CHILD'"
            ).fetchone()
        self.assertEqual(got, ("I_NEU_CN",))

    def test_ror_gravity_binomial_rejects_small_noise_uses_symmetric_relations_and_updates_recovered(self):
        # Exact binomial test rejects 2-vs-1 and uncorroborated 3-vs-1, but accepts decisive 10-vs-1 and confirmed 3-vs-1.
        r_hi2 = ("A1", "I1", "Twin Univ", "CN", 2, "01a")
        r_lo1 = ("A1", "I2", "Twin Univ", "US", 1, "02b")
        r_hi3 = ("A1", "I1", "Twin Univ", "CN", 3, "01a")
        r_hi10 = ("A1", "I1", "Twin Univ", "CN", 10, "01a")
        self.assertIsNone(ror_gravity.gravity_direction(r_hi2, r_lo1))
        self.assertIsNone(ror_gravity.gravity_direction(r_hi2, r_lo1, confirmed_keep=True))
        self.assertIsNone(ror_gravity.gravity_direction(r_hi3, r_lo1, confirmed_keep=False))
        self.assertEqual(ror_gravity.gravity_direction(r_hi3, r_lo1, confirmed_keep=True), (r_hi3, r_lo1))
        self.assertEqual(ror_gravity.gravity_direction(r_hi10, r_lo1, confirmed_keep=False), (r_hi10, r_lo1))

        # Symmetric ROR relationship: only p2 lists r1 -> must still treat as related and not merge.
        histories = [
            ("A1", "I1", "Twin Univ", "CN", 10, "01parent0"),
            ("A1", "I2", "Twin Univ", "US", 1, "02branch0"),
        ]
        profiles = {
            "01parent0": {"id": "https://ror.org/01parent0", "locations": [{"geonames_details": {"country_code": "CN"}}], "relationships": []},
            "02branch0": {"id": "https://ror.org/02branch0", "locations": [{"geonames_details": {"country_code": "US"}}],
                          "relationships": [{"type": "parent", "id": "https://ror.org/01parent0"}]},
        }
        with mock.patch.object(ror_gravity, "get_author_inst_histories", return_value=histories), \
             mock.patch.object(ror_gravity, "get_ror_profile", side_effect=lambda r: profiles.get(r)):
            self.assertEqual(ror_gravity.run_ror_phases(), [])

        # apply_author_inst_merges also redirects recovered_affiliations without PK collisions.
        with get_staging_connection() as conn:
            conn.execute("INSERT INTO authors (author_id, name) VALUES ('A_REC', 'Alice')")
            conn.executemany(
                "INSERT INTO institutions (inst_id, display_name, location_code) VALUES (?, ?, ?)",
                [("I_KEEP", "Twin Univ", "CN"), ("I_BAD", "Twin Univ", "US")],
            )
            conn.executemany(
                "INSERT INTO recovered_affiliations (paper_id, author_id, inst_id, raw_string, method) VALUES (?, ?, ?, ?, ?)",
                [
                    ("P_R1", "A_REC", "I_BAD", "Twin Univ", "same string"),
                    # P_R2 already has both I_KEEP and I_BAD -> I_BAD row must be removed without PK conflict.
                    ("P_R2", "A_REC", "I_KEEP", "Twin Univ", "same string"),
                    ("P_R2", "A_REC", "I_BAD", "Twin Univ", "same string"),
                ],
            )
            conn.commit()
        apply_merges.apply_author_inst_merges([("A_REC", "I_BAD", "I_KEEP")])
        with get_staging_connection() as conn:
            got_rec = conn.execute(
                "SELECT paper_id, inst_id FROM recovered_affiliations WHERE author_id = 'A_REC' ORDER BY paper_id, inst_id"
            ).fetchall()
        self.assertEqual(got_rec, [("P_R1", "I_KEEP"), ("P_R2", "I_KEEP")])

    def test_merge_global_institutions_fuzzy_preserves_ror_and_prevents_distinct_ror_bridges(self):
        with get_staging_connection() as conn:
            conn.executemany(
                "INSERT INTO institutions (inst_id, ror, openalex_id, display_name, location_code) VALUES (?, ?, ?, ?, ?)",
                [
                    # ROR-verified shorter display name must beat verbose ROR-less stub.
                    ("I_WITH_ROR", "01good000", "I_WITH_ROR", "Zurich Quantum Lab", "CH"),
                    ("I_VERBOSE_STUB", None, "I_VERBOSE_STUB", "The National Zurich Quantum Research Lab", "CH"),
                    # Two distinct RORs + a ROR-less intermediate with matching normalized name -> never bridge.
                    ("I_ROR_A", "01rora000", "I_ROR_A", "Alpha Center", "US"),
                    ("I_ROR_B", "02rorb000", "I_ROR_B", "Alpha Research Center", "US"),
                    ("I_BRIDGE", None, "I_BRIDGE", "National Alpha Center", "US"),
                ],
            )
            conn.commit()
        merges = institution_clustering.merge_global_institutions_fuzzy()
        self.assertEqual(merges.get("I_VERBOSE_STUB"), "I_WITH_ROR")
        self.assertNotIn("I_WITH_ROR", merges)
        self.assertNotIn("I_ROR_A", merges)
        self.assertNotIn("I_ROR_B", merges)
        self.assertNotIn("I_BRIDGE", merges)

    def test_enrich_missing_locations_preserves_existing_ror_and_prepare_merges_preserves_chains(self):
        ror_client.load_ror_dump_records([
            {
                "id": "https://ror.org/01keep000",
                "status": "active",
                "names": [{"value": "Existing ROR Org", "types": ["ror_display"]}],
                "locations": [{"geonames_details": {"country_code": "NL"}}],
            },
            {
                "id": "https://ror.org/02other00",
                "status": "active",
                "names": [{"value": "Conflicting Name Org", "types": ["ror_display"]}],
                "locations": [{"geonames_details": {"country_code": "DE"}}],
            },
        ], source="test")
        with get_staging_connection() as conn:
            # Has existing ROR 01keep000, display_name matches 02other00 -> must keep 01keep000 and set NL.
            conn.execute(
                "INSERT INTO institutions (inst_id, ror, display_name, location_code) VALUES ('I_EX', '01keep000', 'Conflicting Name Org', NULL)"
            )
            conn.commit()
        n = ror_enrichment.enrich_missing_locations(use_apis=False)
        self.assertEqual(n, 1)
        with get_staging_connection() as conn:
            row = conn.execute("SELECT ror, location_code FROM institutions WHERE inst_id = 'I_EX'").fetchone()
        self.assertEqual(row, ("01keep000", "NL"))

        # Sequential automatic stage targeting already-redirected X (X -> Y, then Z -> X) must flatten to Z -> Y, X -> Y.
        final, cleared = apply_merges._prepare_merges({"X": "Y"}, {"Z": "X"}, flatten=True)
        self.assertEqual(final, {"X": "Y", "Z": "Y"})
        self.assertEqual(cleared, [])


class RorLocationAndSuccessorTests(unittest.TestCase):
    def setUp(self):
        _env.fresh_staging()
        _env.fresh_cache()

    def test_reconcile_ror_locations_and_offline_missing_location_enrichment(self):
        ror_client.load_ror_dump_records([
            {
                "id": "https://ror.org/01astri00",
                "status": "active",
                "names": [{"value": "Applied Science and Technology Research Institute", "types": ["ror_display"]}],
                "locations": [{"geonames_details": {"country_code": "NL", "name": "Delft"}}],
            },
            {
                "id": "https://ror.org/01miss000",
                "status": "active",
                "names": [{"value": "Missing Location Lab", "types": ["ror_display"]}],
                "locations": [{"geonames_details": {"country_code": "DE", "name": "Munich"}}],
            },
        ], source="test")
        with get_staging_connection() as conn:
            conn.executemany(
                "INSERT INTO institutions (inst_id, ror, display_name, location_code) VALUES (?, ?, ?, ?)",
                [
                    ("I_ASTRI", "01astri00", "Applied Science and Technology Research Institute", "BE"),
                    ("I_MISS", None, "Missing Location Lab", None),
                ],
            )
            conn.commit()

        enriched = ror_enrichment.enrich_missing_locations(use_apis=False)
        reconciled = ror_enrichment.reconcile_ror_locations()
        self.assertEqual((enriched, reconciled), (1, 1))
        with get_staging_connection() as conn:
            got = dict(conn.execute("SELECT inst_id, location_code FROM institutions").fetchall())
        self.assertEqual(got, {"I_ASTRI": "NL", "I_MISS": "DE"})

    def test_merge_inactive_ror_successors_merges_unique_active_only(self):
        ror_client.load_ror_dump_records([
            {
                "id": "https://ror.org/01oldtech",
                "status": "inactive",
                "names": [{"value": "Tokyo Institute of Technology", "types": ["ror_display"]}],
                "locations": [{"geonames_details": {"country_code": "JP"}}],
                "relationships": [{"type": "successor", "id": "https://ror.org/02scitokyo"}],
            },
            {
                "id": "https://ror.org/02scitokyo",
                "status": "active",
                "names": [{"value": "Institute of Science Tokyo", "types": ["ror_display"]}],
                "locations": [{"geonames_details": {"country_code": "JP"}}],
                "relationships": [],
            },
            {
                "id": "https://ror.org/03split00",
                "status": "inactive",
                "names": [{"value": "Split Org", "types": ["ror_display"]}],
                "locations": [{"geonames_details": {"country_code": "FR"}}],
                "relationships": [
                    {"type": "successor", "id": "https://ror.org/04parta00"},
                    {"type": "successor", "id": "https://ror.org/05partb00"},
                ],
            },
            {
                "id": "https://ror.org/06nosucc0",
                "status": "withdrawn",
                "names": [{"value": "Closed Org", "types": ["ror_display"]}],
                "locations": [{"geonames_details": {"country_code": "US"}}],
                "relationships": [],
            },
            {
                "id": "https://ror.org/07missing",
                "status": "inactive",
                "names": [{"value": "Unstaged Successor Org", "types": ["ror_display"]}],
                "locations": [{"geonames_details": {"country_code": "GB"}}],
                "relationships": [{"type": "successor", "id": "https://ror.org/08notinstg"}],
            },
        ], source="test")
        with get_staging_connection() as conn:
            conn.executemany(
                "INSERT INTO institutions (inst_id, ror, display_name, location_code) VALUES (?, ?, ?, ?)",
                [
                    ("I_OLD", "01oldtech", "Tokyo Institute of Technology", "JP"),
                    ("I_NEW", "02scitokyo", "Institute of Science Tokyo", "JP"),
                    ("I_SPLIT", "03split00", "Split Org", "FR"),
                    ("I_CLOSED", "06nosucc0", "Closed Org", "US"),
                    ("I_UNSTAGED", "07missing", "Unstaged Successor Org", "GB"),
                ],
            )
            conn.commit()

        merges = ror_enrichment.merge_inactive_ror_successors()
        self.assertEqual(merges, {"I_OLD": "I_NEW"})

    def test_merge_same_ror_institutions_consolidates_duplicate_bare_rors(self):
        with get_staging_connection() as conn:
            conn.executemany(
                "INSERT INTO institutions (inst_id, ror, display_name, location_code) VALUES (?, ?, ?, ?)",
                [
                    ("I_TUD_MAIN", "02e2c7k09", "Delft University of Technology", "NL"),
                    ("I_TUD_DUP", "https://ror.org/02e2c7k09", "TU Delft", "NL"),
                    ("ROR_02e2c7k09", "02e2c7k09", "Delft University of Technology", "NL"),
                    ("I_OTHER", "042nb2s44", "MIT", "US"),
                ],
            )
            for k in range(3):
                conn.execute(
                    "INSERT INTO authorships (paper_id, author_id, openalex_institution_id) VALUES (?, 'A1', 'I_TUD_MAIN')",
                    (f"P{k}",),
                )
            conn.execute(
                "INSERT INTO authorships (paper_id, author_id, openalex_institution_id) VALUES ('P9', 'A1', 'I_TUD_DUP')"
            )
            conn.commit()
        merges = ror_enrichment.merge_same_ror_institutions()
        self.assertEqual(merges, {"I_TUD_DUP": "I_TUD_MAIN", "ROR_02e2c7k09": "I_TUD_MAIN"})

    def test_merge_inactive_ror_successors_follows_multihop_and_upserts_unstaged_active_successor(self):
        ror_client.load_ror_dump_records([
            {
                "id": "https://ror.org/01hop1000",
                "status": "inactive",
                "names": [{"value": "Hop One Org", "types": ["ror_display"]}],
                "locations": [{"geonames_details": {"country_code": "JP"}}],
                "relationships": [{"type": "successor", "id": "https://ror.org/02hop2000"}],
            },
            {
                "id": "https://ror.org/02hop2000",
                "status": "inactive",
                "names": [{"value": "Hop Two Org", "types": ["ror_display"]}],
                "locations": [{"geonames_details": {"country_code": "JP"}}],
                "relationships": [{"type": "successor", "id": "https://ror.org/03final00"}],
            },
            {
                "id": "https://ror.org/03final00",
                "status": "active",
                "names": [{"value": "Final Active Successor", "types": ["ror_display"]}],
                "locations": [{"geonames_details": {"country_code": "JP"}}],
                "relationships": [],
            },
            {
                "id": "https://ror.org/09cyca000",
                "status": "inactive",
                "names": [{"value": "Cycle A", "types": ["ror_display"]}],
                "locations": [{"geonames_details": {"country_code": "DE"}}],
                "relationships": [{"type": "successor", "id": "https://ror.org/09cycb000"}],
            },
            {
                "id": "https://ror.org/09cycb000",
                "status": "inactive",
                "names": [{"value": "Cycle B", "types": ["ror_display"]}],
                "locations": [{"geonames_details": {"country_code": "DE"}}],
                "relationships": [{"type": "successor", "id": "https://ror.org/09cyca000"}],
            },
        ], source="test")
        with get_staging_connection() as conn:
            conn.executemany(
                "INSERT INTO institutions (inst_id, ror, display_name, location_code) VALUES (?, ?, ?, ?)",
                [
                    ("I_HOP1", "01hop1000", "Hop One Org", "JP"),
                    ("I_CYCA", "09cyca000", "Cycle A", "DE"),
                ],
            )
            conn.commit()
        merges = ror_enrichment.merge_inactive_ror_successors(use_apis=False)
        self.assertEqual(merges, {"I_HOP1": "ROR_03final00"})
        with get_staging_connection() as conn:
            row = conn.execute(
                "SELECT ror, display_name, location_code FROM institutions WHERE inst_id = 'ROR_03final00'"
            ).fetchone()
        self.assertEqual(row, ("03final00", "Final Active Successor", "JP"))

    def test_collapse_redundant_ror_shells_collapses_3level_chain_and_preserves_2level_and_partners(self):
        ror_client.load_ror_dump_records([
            {
                "id": "https://ror.org/00jjx8s55",
                "status": "active",
                "names": [
                    {"value": "Commissariat à l'Énergie Atomique et aux Énergies Alternatives", "types": ["ror_display"]},
                    {"value": "CEA", "types": ["acronym"]},
                ],
                "locations": [{"geonames_details": {"country_code": "FR"}}],
                "relationships": [{"type": "child", "id": "https://ror.org/03n15ch10"}],
            },
            {
                "id": "https://ror.org/03n15ch10",
                "status": "active",
                "names": [{"value": "CEA Paris-Saclay", "types": ["ror_display"]}],
                "locations": [{"geonames_details": {"country_code": "FR"}}],
                "relationships": [
                    {"type": "parent", "id": "https://ror.org/00jjx8s55"},
                    {"type": "child", "id": "https://ror.org/0247p4w70"},
                ],
            },
            {
                "id": "https://ror.org/0247p4w70",
                "status": "active",
                "names": [{"value": "SPEC", "types": ["ror_display"]}],
                "locations": [{"geonames_details": {"country_code": "FR"}}],
                "relationships": [
                    {"type": "parent", "id": "https://ror.org/03n15ch10"},
                    {"type": "parent", "id": "https://ror.org/02feahw73"},
                ],
            },
            {
                "id": "https://ror.org/02feahw73",
                "status": "active",
                "names": [{"value": "CNRS", "types": ["ror_display"]}],
                "locations": [{"geonames_details": {"country_code": "FR"}}],
                "relationships": [{"type": "child", "id": "https://ror.org/0247p4w70"}],
            },
            {
                "id": "https://ror.org/013cjyk83",
                "status": "active",
                "names": [
                    {"value": "Université Paris Sciences et Lettres", "types": ["ror_display"]},
                    {"value": "PSL", "types": ["acronym"]},
                ],
                "locations": [{"geonames_details": {"country_code": "FR"}}],
                "relationships": [{"type": "child", "id": "https://ror.org/05a0dhs15"}],
            },
            {
                "id": "https://ror.org/05a0dhs15",
                "status": "active",
                "names": [{"value": "École Normale Supérieure - PSL", "types": ["ror_display"]}],
                "locations": [{"geonames_details": {"country_code": "FR"}}],
                "relationships": [
                    {"type": "parent", "id": "https://ror.org/013cjyk83"},
                    {"type": "child", "id": "https://ror.org/01lkb0000"},
                ],
            },
            {
                "id": "https://ror.org/02en5vm52",
                "status": "active",
                "names": [{"value": "Sorbonne Université", "types": ["ror_display"]}],
                "locations": [{"geonames_details": {"country_code": "FR"}}],
                "relationships": [{"type": "child", "id": "https://ror.org/01lkb0000"}],
            },
            {
                "id": "https://ror.org/01lkb0000",
                "status": "active",
                "names": [{"value": "LKB", "types": ["ror_display"]}],
                "locations": [{"geonames_details": {"country_code": "FR"}}],
                "relationships": [
                    {"type": "parent", "id": "https://ror.org/02feahw73"},
                    {"type": "parent", "id": "https://ror.org/02en5vm52"},
                    {"type": "parent", "id": "https://ror.org/05a0dhs15"},
                ],
            },
            {
                "id": "https://ror.org/00jc20583",
                "status": "active",
                "names": [{"value": "University of Colorado System", "types": ["ror_display"]}],
                "locations": [{"geonames_details": {"country_code": "US"}}],
                "relationships": [{"type": "child", "id": "https://ror.org/02ttsq026"}],
            },
            {
                "id": "https://ror.org/02ttsq026",
                "status": "active",
                "names": [{"value": "University of Colorado Boulder", "types": ["ror_display"]}],
                "locations": [{"geonames_details": {"country_code": "US"}}],
                "relationships": [
                    {"type": "parent", "id": "https://ror.org/00jc20583"},
                    {"type": "child", "id": "https://ror.org/01jila000"},
                ],
            },
            {
                "id": "https://ror.org/01jila000",
                "status": "active",
                "names": [{"value": "JILA", "types": ["ror_display"]}],
                "locations": [{"geonames_details": {"country_code": "US"}}],
                "relationships": [{"type": "parent", "id": "https://ror.org/02ttsq026"}],
            },
        ], source="test")
        with get_staging_connection() as conn:
            conn.executemany(
                "INSERT INTO institutions (inst_id, ror, display_name, location_code) VALUES (?, ?, ?, ?)",
                [
                    ("I_CEA", "00jjx8s55", "Commissariat à l'Énergie Atomique et aux Énergies Alternatives", "FR"),
                    ("I_CEAPS", "03n15ch10", "CEA Paris-Saclay", "FR"),
                    ("I_SPEC", "0247p4w70", "SPEC", "FR"),
                    ("I_CNRS", "02feahw73", "CNRS", "FR"),
                    ("I_PSL", "013cjyk83", "Université Paris Sciences et Lettres", "FR"),
                    ("I_ENS", "05a0dhs15", "École Normale Supérieure - PSL", "FR"),
                    ("I_SORB", "02en5vm52", "Sorbonne Université", "FR"),
                    ("I_LKB", "01lkb0000", "LKB", "FR"),
                    ("I_CUSYS", "00jc20583", "University of Colorado System", "US"),
                    ("I_CUB", "02ttsq026", "University of Colorado Boulder", "US"),
                    ("I_JILA", "01jila000", "JILA", "US"),
                ],
            )
            # Single-string 3-level CEA chain + CNRS partner -> collapse only I_CEAPS -> I_CEA.
            single_cea = json.dumps(["SPEC, CEA Paris-Saclay, CNRS, France"])
            for iid in ("I_CEA", "I_CEAPS", "I_SPEC", "I_CNRS"):
                conn.execute(
                    "INSERT INTO authorships (paper_id, author_id, openalex_institution_id, raw_affiliation_strings) VALUES ('P_CEA', 'A1', ?, ?)",
                    (iid, single_cea),
                )
            # Single-string joint partnership with independent grande école (PSL <- ENS <- LKB, CNRS, Sorbonne) -> preserve all.
            single_lkb = json.dumps(["LKB, ENS, PSL, CNRS, Sorbonne Université, Paris, France"])
            for iid in ("I_PSL", "I_ENS", "I_CNRS", "I_SORB", "I_LKB"):
                conn.execute(
                    "INSERT INTO authorships (paper_id, author_id, openalex_institution_id, raw_affiliation_strings) VALUES ('P_LKB', 'A2', ?, ?)",
                    (iid, single_lkb),
                )
            # Single-string unstated "University of Colorado System" umbrella -> collapse I_CUSYS -> I_CUB.
            single_cu = json.dumps(["JILA, University of Colorado, Boulder, CO 80309, USA"])
            for iid in ("I_CUSYS", "I_CUB", "I_JILA"):
                conn.execute(
                    "INSERT INTO authorships (paper_id, author_id, openalex_institution_id, raw_affiliation_strings) VALUES ('P_CU', 'A4', ?, ?)",
                    (iid, single_cu),
                )
            # Multi-string row where parent & child are listed separately -> untouched.
            multi_cea = json.dumps(["SPEC, CEA Paris-Saclay", "CEA, France"])
            for iid in ("I_CEA", "I_CEAPS", "I_SPEC"):
                conn.execute(
                    "INSERT INTO authorships (paper_id, author_id, openalex_institution_id, raw_affiliation_strings) VALUES ('P_MULTI', 'A3', ?, ?)",
                    (iid, multi_cea),
                )
            # HAL-duplicated 2-element list (deduplicates to 1 string) -> must collapse I_CEAPS -> I_CEA.
            hal_cea = json.dumps([
                "SPEC, CEA Paris-Saclay, CNRS, 91191 Gif-sur-Yvette, France",
                "SPEC, CEA Paris-Saclay, CNRS, Gif-sur-Yvette, 91191, France",
            ])
            for iid in ("I_CEA", "I_CEAPS", "I_SPEC", "I_CNRS"):
                conn.execute(
                    "INSERT INTO authorships (paper_id, author_id, openalex_institution_id, raw_affiliation_strings) VALUES ('P_HAL', 'A5', ?, ?)",
                    (iid, hal_cea),
                )
            # Genuine 2-affiliation row where chain is contained in string 0 and string 1 is unrelated -> collapse I_CEAPS -> I_CEA.
            conn.execute("INSERT INTO institutions (inst_id, ror, display_name, location_code) VALUES ('I_OXF', '052gg0110', 'University of Oxford', 'GB')")
            two_affil = json.dumps(["SPEC, CEA Paris-Saclay, CNRS, France", "University of Oxford, Oxford, UK"])
            for iid in ("I_CEA", "I_CEAPS", "I_SPEC", "I_OXF"):
                conn.execute(
                    "INSERT INTO authorships (paper_id, author_id, openalex_institution_id, raw_affiliation_strings) VALUES ('P_TWO', 'A6', ?, ?)",
                    (iid, two_affil),
                )
            conn.commit()
        corrections = institution_clustering.collapse_redundant_ror_shells()
        self.assertEqual(
            corrections,
            [
                ("P_CEA", "A1", "I_CEAPS", "I_CEA"),
                ("P_CU", "A4", "I_CUSYS", "I_CUB"),
                ("P_HAL", "A5", "I_CEAPS", "I_CEA"),
                ("P_TWO", "A6", "I_CEAPS", "I_CEA"),
            ],
        )
        apply_merges.apply_paper_local_merges(corrections)
        with get_staging_connection() as conn:
            eff = sorted({
                r[0]
                for r in conn.execute(
                    "SELECT COALESCE(corrected_institution_id, openalex_institution_id) FROM authorships WHERE paper_id = 'P_CEA' AND author_id = 'A1'"
                )
            })
        self.assertEqual(eff, ["I_CEA", "I_CNRS", "I_SPEC"])

    def test_fix_location_contradictions_repairs_twins_and_generic_units_while_sparing_joint_and_compound_rows(self):
        ror_client.load_ror_dump_records([
            {
                "id": "https://ror.org/038t36y30",
                "status": "active",
                "names": [
                    {"value": "Heidelberg University", "types": ["ror_display"]},
                    {"value": "Universität Heidelberg", "types": ["label"]},
                ],
                "locations": [{"geonames_details": {"country_code": "DE", "name": "Heidelberg", "lat": 49.41, "lng": 8.69}}],
            },
            {
                "id": "https://ror.org/00q32j219",
                "status": "active",
                "names": [{"value": "Boehringer Ingelheim (Germany)", "types": ["ror_display"]}],
                "locations": [{"geonames_details": {"country_code": "DE", "name": "Ingelheim am Rhein", "lat": 49.97, "lng": 8.06}}],
            },
            {
                "id": "https://ror.org/0507j3z22",
                "status": "active",
                "names": [{"value": "Quantinuum (United Kingdom)", "types": ["ror_display"]}],
                "locations": [{"geonames_details": {"country_code": "GB", "name": "Cambridge", "lat": 52.2, "lng": 0.12}}],
            },
            {
                "id": "https://ror.org/054hmd463",
                "status": "active",
                "names": [{"value": "Toshiba (United Kingdom)", "types": ["ror_display"]}],
                "locations": [{"geonames_details": {"country_code": "GB", "name": "Cambridge", "lat": 52.2, "lng": 0.12}}],
            },
            {
                "id": "https://ror.org/001salern",
                "status": "active",
                "names": [{"value": "University of Salerno", "types": ["ror_display"]},
                          {"value": "Università di Salerno", "types": ["label"]}],
                "locations": [{"geonames_details": {"country_code": "IT", "name": "Salerno"}}],
            },
        ], source="test")
        with get_staging_connection() as conn:
            conn.executemany(
                "INSERT INTO institutions (inst_id, ror, display_name, location_code) VALUES (?, ?, ?, ?)",
                [
                    ("I_ITP_CH", "00itpch00", "Institute for Theoretical Physics", "CH"),
                    ("I_HEID", "038t36y30", "Heidelberg University", "DE"),
                    ("I_QUS", "03ssvsv78", "Quantinuum (United States)", "US"),
                    ("I_QUK", "0507j3z22", "Quantinuum (United Kingdom)", "GB"),
                    ("I_TOSH_JP", "0326v3z14", "Toshiba (Japan)", "JP"),
                    ("I_TOSH_UK", "054hmd463", "Toshiba (United Kingdom)", "GB"),
                    ("I_BI_CN", "05hczvf86", "Boehringer Ingelheim (China)", "CN"),
                    ("I_BI_DE", "00q32j219", "Boehringer Ingelheim (Germany)", "DE"),
                    ("I_CNRS", "02feahw73", "Centre National de la Recherche Scientifique", "FR"),
                    ("I_WUPP", "00wupp000", "University of Wuppertal", "DE"),
                    ("I_SALERNO", "001salern", "University of Salerno", "IT"),
                ],
            )
            rows = [
                # 1. Generic ETH ITP (CH) mistakenly attached to Universität Heidelberg (DE) -> fix to I_HEID.
                ("P_HEID", "A1", "I_ITP_CH", json.dumps(["Institut für Theoretische Physik, Universität Heidelberg, 69120 Heidelberg, Germany"])),
                # 2. Quantinuum US attached to London UK (with email) -> fix to I_QUK.
                ("P_QUK", "A2", "I_QUS", json.dumps(["Quantinuum, London, UK. user@quantinuum.com"])),
                # 3. Toshiba Japan attached to Toshiba Research Europe UK -> fix to I_TOSH_UK.
                ("P_TOSH", "A3", "I_TOSH_JP", json.dumps(["Toshiba Research Europe Ltd., Cambridge, UK"])),
                # 4. Boehringer China attached to Ingelheim am Rhein, Germany -> fix to I_BI_DE.
                ("P_BI", "A4", "I_BI_CN", json.dumps(["Quantum Lab, Boehringer Ingelheim, Ingelheim am Rhein, Germany"])),
                # 5. International joint lab (MajuLab IRL 3654) -> must not touch.
                ("P_MAJU", "A5", "I_CNRS", json.dumps(["MajuLab, International Joint Research Unit IRL 3654, CNRS, NUS, Singapore"])),
                # 6. Compound string naming two locations (CH and DE) -> must not touch.
                ("P_COMP", "A6", "I_ITP_CH", json.dumps([
                    "Institute for Theoretical Physics, ETH Zurich, 8093 Zurich, Switzerland and Universität Heidelberg, 69120 Heidelberg, Germany"
                ])),
                # 7. Legitimate named cross-border institution (University of Wuppertal + Università di Salerno, Italy) -> must not overwrite Wuppertal.
                ("P_CROSS", "A7", "I_WUPP", json.dumps([
                    "Dipartimento di Fisica, University of Wuppertal, Università di Salerno, Italy"
                ])),
            ]
            conn.executemany(
                "INSERT INTO authorships (paper_id, author_id, openalex_institution_id, raw_affiliation_strings) VALUES (?, ?, ?, ?)",
                rows,
            )
            conn.commit()

        from pathlib import Path
        real_aliases = Path(__file__).resolve().parents[2] / "data/institution_aliases.json"
        audit_events: list[dict] = []
        with mock.patch.object(institution_clustering, "_audit", side_effect=audit_events.append):
            corrections = institution_clustering.fix_location_contradictions(aliases_path=real_aliases)

        self.assertEqual(
            sorted(corrections),
            sorted([
                ("P_HEID", "A1", "I_ITP_CH", "I_HEID"),
                ("P_QUK", "A2", "I_QUS", "I_QUK"),
                ("P_TOSH", "A3", "I_TOSH_JP", "I_TOSH_UK"),
                ("P_BI", "A4", "I_BI_CN", "I_BI_DE"),
            ]),
        )
        self.assertEqual(len(audit_events), 4)
        for ev in audit_events:
            self.assertEqual(ev["action"], "location-contradiction")
            self.assertNotIn("@", json.dumps(ev))

    def test_fix_location_contradictions_only_moves_credit_between_different_places(self):
        # Made-up names and private-use codes: the rule compares the records' locations, never a particular place.
        def record(ror, name, code, lat, lng):
            return {
                "id": f"https://ror.org/{ror}",
                "status": "active",
                "names": [{"value": name, "types": ["ror_display"]}],
                "locations": [{"geonames_details": {"country_code": code, "name": "Alpha City", "lat": lat, "lng": lng}}],
            }

        ror_client.load_ror_dump_records([
            record("0alpha0xa", "Alpha Institute", "XA", 10.0, 20.0),
            record("0alpha0xb", "Alpha Institute", "XB", 10.0, 20.0),   # the same place under another code
            record("0delta0xa", "Delta Institute", "XA", 10.0, 20.0),
            record("0delta0xb", "Delta Institute", "XB", 40.0, 50.0),   # a different place
            record("0omega0xb", "Omega Institute", "XB", 40.0, 50.0),
        ], source="test")
        with get_staging_connection() as conn:
            conn.executemany(
                "INSERT INTO institutions (inst_id, ror, display_name, location_code) VALUES (?, ?, ?, ?)",
                [
                    ("I_ALPHA_XA", "0alpha0xa", "Alpha Institute", "XA"),
                    ("I_ALPHA_XB", "0alpha0xb", "Alpha Institute", "XB"),
                    ("I_DELTA_XA", "0delta0xa", "Delta Institute", "XA"),
                    ("I_DELTA_XB", "0delta0xb", "Delta Institute", "XB"),
                    ("I_OMEGA_XA", None, "Omega Institute", "XA"),          # no known location
                    ("I_OMEGA_XB", "0omega0xb", "Omega Institute", "XB"),
                    ("I_SIGMA_XA", "0sigma0xa", "Sigma Institute", "XA"),
                    ("I_SIGMA_XB", None, "Sigma Institute", "XB"),          # no known location
                ],
            )
            conn.executemany(
                "INSERT INTO authorships (paper_id, author_id, openalex_institution_id, raw_affiliation_strings) VALUES (?, ?, ?, ?)",
                [
                    ("P_ALPHA", "A1", "I_ALPHA_XA", json.dumps(["Alpha Institute, Beta Land"])),
                    ("P_DELTA", "A2", "I_DELTA_XA", json.dumps(["Delta Institute, Beta Land"])),
                    ("P_OMEGA", "A3", "I_OMEGA_XA", json.dumps(["Omega Institute, Beta Land"])),
                    ("P_SIGMA", "A4", "I_SIGMA_XA", json.dumps(["Sigma Institute, Beta Land"])),
                ],
            )
            conn.commit()
        from pathlib import Path
        table = {"beta land": "XB", "gamma land": "XA"}
        with mock.patch("pipeline.core.institutions._location_name_map", return_value=table), \
                mock.patch.object(institution_clustering, "_audit"):
            corrections = institution_clustering.fix_location_contradictions(aliases_path=Path("/nonexistent"))
        # Different places: credit moves. Same place under two codes, or a target with no known location: it stays.
        self.assertEqual(sorted(corrections), [
            ("P_DELTA", "A2", "I_DELTA_XA", "I_DELTA_XB"),
            ("P_OMEGA", "A3", "I_OMEGA_XA", "I_OMEGA_XB"),
        ])


class AffiliationQuarantineAndBuildIntegrationTests(unittest.TestCase):
    def test_secondary_recovery_and_explosion_quarantine_flow_into_serve_facts(self):
        test_credit.stage()
        with get_staging_connection() as conn:
            # Add a secondary recovered affiliation for author A on P1 (already has I1 -> should now split I1 & I4).
            conn.execute(
                "INSERT INTO recovered_affiliations VALUES ('P1', 'A', 'I4', 'Institute Z, Paris', 'secondary: same string')"
            )
            # Add an exploded author-paper row (16 institutions) on a new paper P_EXP.
            conn.execute(
                "INSERT INTO papers (paper_id, title, year, venue_id, venue_name, total_authors) "
                "VALUES ('P_EXP', 'Exploded paper', 2024, ?, 'PRX Quantum', 1)",
                (test_credit.VENUE,),
            )
            conn.execute("INSERT INTO paper_classes VALUES ('P_EXP', 'research', 1, '')")
            conn.execute("INSERT INTO authors (author_id, name) VALUES ('A_EXP', 'Exploded Author')")
            for k in range(16):
                iid = f"I_EXP_{k}"
                conn.execute(
                    "INSERT INTO institutions (inst_id, display_name, location_code) VALUES (?, ?, 'US')",
                    (iid, f"Fake Inst {k}"),
                )
                conn.execute(
                    "INSERT INTO authorships (paper_id, author_id, openalex_author_id, openalex_institution_id) "
                    "VALUES ('P_EXP', 'A_EXP', 'A_EXP', ?)",
                    (iid,),
                )
            conn.commit()

        self.assertEqual(quarantine_exploded_affiliations(max_institutions=15), 1)
        db = test_credit.build()
        try:
            # Author A on P1 should now have both I1 and I4 (splitting 1/3 -> 1/6 each).
            a_p1 = dict(db.execute(
                "SELECT institution_id, ROUND(adjusted_fractional_share, 9) "
                "FROM author_institution_paper_facts WHERE author_id = 'A' AND paper_id = 'P1'"
            ).fetchall())
            self.assertEqual(a_p1, {"I1": 0.166666667, "I4": 0.166666667})

            # Exploded author still gets credit for P_EXP in author_paper_facts,
            # but none of the 16 spurious institutions appear in author_institution_paper_facts.
            self.assertEqual(
                db.execute("SELECT fractional_share FROM author_paper_facts WHERE author_id = 'A_EXP' AND paper_id = 'P_EXP'").fetchone(),
                (1.0,),
            )
            self.assertEqual(
                db.execute("SELECT COUNT(*) FROM author_institution_paper_facts WHERE author_id = 'A_EXP' AND paper_id = 'P_EXP'").fetchone()[0],
                0,
            )
        finally:
            db.close()

    def test_parent_and_child_ror_affiliations_both_retained_when_stated(self):
        test_credit.stage()
        with get_staging_connection() as conn:
            conn.executemany(
                "INSERT INTO institutions (inst_id, ror, display_name, location_code) VALUES (?, ?, ?, ?)",
                [
                    ("I_PARENT", "02e2c7k09", "Delft University of Technology", "NL"),
                    ("I_CHILD", "044y0c954", "QuTech", "NL"),
                ],
            )
            conn.execute(
                "INSERT INTO papers (paper_id, title, year, venue_id, venue_name, total_authors) "
                "VALUES ('P_PC', 'Joint paper', 2024, ?, 'PRX Quantum', 1)",
                (test_credit.VENUE,),
            )
            conn.execute("INSERT INTO paper_classes VALUES ('P_PC', 'research', 1, '')")
            conn.execute("INSERT INTO authors (author_id, name) VALUES ('A_PC', 'Joint Author')")
            conn.executemany(
                "INSERT INTO authorships (paper_id, author_id, openalex_author_id, openalex_institution_id, raw_affiliation_strings) "
                "VALUES ('P_PC', 'A_PC', 'A_PC', ?, ?)",
                [
                    ("I_PARENT", json.dumps(["QuTech, Delft University of Technology"])),
                    ("I_CHILD", json.dumps(["QuTech, Delft University of Technology"])),
                ],
            )
            conn.commit()
        db = test_credit.build()
        try:
            got = dict(db.execute(
                "SELECT institution_id, ROUND(adjusted_fractional_share, 9) "
                "FROM author_institution_paper_facts WHERE author_id = 'A_PC' AND paper_id = 'P_PC'"
            ).fetchall())
            self.assertEqual(got, {"I_CHILD": 0.5, "I_PARENT": 0.5})
        finally:
            db.close()

    def test_quarantined_explosion_with_clean_affiliations_recovers_into_serve_facts(self):
        test_credit.stage()
        with get_staging_connection() as conn:
            conn.execute(
                "INSERT INTO papers (paper_id, title, year, venue_id, venue_name, total_authors) "
                "VALUES ('P_EXP_REC', 'Recovered Exploded Paper', 2024, ?, 'PRX Quantum', 1)",
                (test_credit.VENUE,),
            )
            conn.execute("INSERT INTO paper_classes VALUES ('P_EXP_REC', 'research', 1, '')")
            conn.execute("INSERT INTO authors (author_id, name) VALUES ('A_EXP_REC', 'Exploded Recovered Author')")
            for k in range(16):
                iid = f"I_EXPBOG_{k}"
                conn.execute(
                    "INSERT INTO institutions (inst_id, display_name, location_code) VALUES (?, ?, 'US')",
                    (iid, f"Synthetic Inst {k}"),
                )
                conn.execute(
                    "INSERT INTO authorships (paper_id, author_id, openalex_author_id, openalex_institution_id, clean_affiliation_strings) "
                    "VALUES ('P_EXP_REC', 'A_EXP_REC', 'A_EXP_REC', ?, ?)",
                    (iid, json.dumps(["Institute A, Cambridge, MA, USA"])),
                )
            # Seed I1 ("Institute A") with 3 agreeing rows in staging known_strings (meeting Wilson 95% min_uses=3).
            conn.executemany(
                "INSERT OR IGNORE INTO authorships (paper_id, author_id, openalex_author_id, openalex_institution_id, raw_affiliation_string) VALUES (?, ?, ?, 'I1', ?)",
                [
                    ("P_SEED_1", "A", "A", "Institute A, Cambridge, MA, USA"),
                    ("P_SEED_2", "A", "A", "Institute A, Cambridge, MA, USA"),
                    ("P_SEED_3", "A", "A", "Institute A, Cambridge, MA, USA"),
                ],
            )
            conn.commit()
        self.assertEqual(quarantine_exploded_affiliations(max_institutions=15), 1)
        counts = recover_affiliations(use_apis=False)
        self.assertEqual(counts.get("anomalous rows recovered"), 1)
        db = test_credit.build()
        try:
            got = dict(db.execute(
                "SELECT institution_id, ROUND(adjusted_fractional_share, 9) "
                "FROM author_institution_paper_facts WHERE author_id = 'A_EXP_REC' AND paper_id = 'P_EXP_REC'"
            ).fetchall())
            self.assertEqual(got, {"I1": 1.0})
        finally:
            db.close()

    def test_collapse_paper_local_institutions_updates_rows_already_merged_by_ror_stages(self):
        _env.fresh_staging()
        with get_staging_connection() as conn:
            conn.execute(
                "INSERT INTO papers (paper_id, title, year, venue_id, venue_name, total_authors) "
                "VALUES ('P_LOC', 'Paper Local', 2024, ?, 'PRX Quantum', 1)",
                (test_credit.VENUE,),
            )
            conn.execute("INSERT INTO authors (author_id, name, orcid) VALUES ('A_LOC', 'Ada Lovelace', '0000-0001-2345-6789')")
            conn.executemany(
                "INSERT INTO institutions (inst_id, display_name, ror, location_code, canonical_inst_id) VALUES (?, ?, ?, 'CH', ?)",
                [
                    ("I_CHILD", "ETH (legacy)", None, "I_CANON"),
                    ("I_CANON", "ETH", None, None),
                    ("I_FULL", "ETH Zurich", "05a28rw58", None),
                ],
            )
            conn.executemany(
                "INSERT INTO authorships (paper_id, author_id, openalex_author_id, openalex_institution_id) VALUES ('P_LOC', 'A_LOC', 'A_LOC', ?)",
                [("I_CHILD",), ("I_FULL",)],
            )
            conn.commit()
        corrections = institution_clustering.collapse_paper_local_institutions()
        self.assertEqual(corrections, [("P_LOC", "A_LOC", "I_CANON", "I_FULL")])
        apply_merges.apply_paper_local_merges(corrections)
        with get_staging_connection() as conn:
            got = conn.execute(
                "SELECT corrected_institution_id FROM authorships WHERE paper_id = 'P_LOC' AND openalex_institution_id = 'I_CHILD'"
            ).fetchone()
        self.assertEqual(got, ("I_FULL",))


if __name__ == "__main__":
    unittest.main()
