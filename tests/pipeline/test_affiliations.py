import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import _env
from pipeline.clients import ror_client
from pipeline.db.connection import get_staging_connection
from pipeline.stages.affiliations import (
    _ror_choice,
    _ror_org_matches_string,
    deduplicate_affiliation_strings,
    is_pseudo_affiliation,
    known_strings,
    locate_unregistered_institutions,
    normalized,
    organization,
    organization_segments,
    quarantine_exploded_affiliations,
    recover_affiliations,
    recover_secondary_affiliations,
)


def add_row(conn, paper, author, string=None, inst=None, strings=None, clean_strings=None, clean_rors=None):
    conn.execute("""INSERT INTO authorships (paper_id, author_id, raw_affiliation_string, openalex_institution_id,
                                             raw_affiliation_strings, clean_affiliation_strings, clean_affiliation_rors)
                    VALUES (?, ?, ?, ?, ?, ?, ?)""",
                 (paper, author, string, inst,
                  json.dumps(strings) if strings is not None else None,
                  json.dumps(clean_strings) if clean_strings is not None else None,
                  json.dumps(clean_rors) if clean_rors is not None else None))


class Strings(unittest.TestCase):
    def test_normalized_ignores_case_accents_spacing_and_punctuation(self):
        self.assertEqual(normalized("Universität  Nordstadt,\nINF 229"), "universitat nordstadt inf 229")
        self.assertEqual(normalized("København & Łódź"), "kobenhavn lodz")
        self.assertEqual(normalized(None), "")

    def test_organization_is_the_text_before_the_first_comma(self):
        self.assertEqual(organization("Apex Quantum Center, Pasadena, CA"), "apex quantum center")

    def test_organization_segments_strips_footnote_markers_but_keeps_real_digits(self):
        self.assertEqual(
            organization_segments("1Department of Physics, 2. University of Bristol; Bristol, UK"),
            ["department of physics", "university of bristol", "bristol", "uk"],
        )
        self.assertEqual(organization_segments("3M Company, St. Paul, MN"), ["3m company", "st paul", "mn"])


class KnownStrings(unittest.TestCase):
    def setUp(self):
        _env.fresh_staging()

    def rows(self, agreeing, other):
        with get_staging_connection() as conn:
            for i in range(agreeing):
                add_row(conn, f"p{i}", "a", "North Tech, Cambridge", "I1")
            for i in range(other):
                add_row(conn, f"q{i}", "a", "North Tech, Cambridge", "I2")
            conn.commit()
            return known_strings(conn)

    def test_a_string_counts_when_90_percent_of_its_uses_agree(self):
        self.assertEqual(self.rows(9, 1), {"north tech cambridge": ["I1"]})

    def test_a_string_that_names_two_institutions_is_left_out(self):
        self.assertEqual(self.rows(8, 2), {"north tech cambridge": []})

    def test_minimum_uses_applies_to_organizations(self):
        with get_staging_connection() as conn:
            add_row(conn, "p1", "a", "Helios Systems, Boulder", "I9")
            add_row(conn, "p2", "a", "Helios Systems, Colorado", "I9")
            conn.commit()
            self.assertEqual(known_strings(conn, key=organization, min_uses=3), {})
            self.assertEqual(known_strings(conn, key=organization, min_uses=2), {"helios systems": ["I9"]})

    def test_wilson_lower_bound_blocks_single_occurrence_misattribution_and_pools_canonical_rors(self):
        with get_staging_connection() as conn:
            # Single-use misattribution (1/1) must not propagate under default known_strings().
            add_row(conn, "p_one", "a1", "Bogus Single Hit Lab, Nowhere", "I_BOGUS")
            # Split ROR duplicates (I_DUP -> I_MAIN) pool 2 + 2 = 4 agreeing uses under canonical I_MAIN.
            conn.executemany(
                "INSERT INTO institutions (inst_id, canonical_inst_id, display_name, location_code) VALUES (?, ?, ?, ?)",
                [
                    ("I_MAIN", None, "Delft University of Technology", "NL"),
                    ("I_DUP", "I_MAIN", "TU Delft", "NL"),
                ],
            )
            add_row(conn, "p_d1", "a1", "TU Delft Quantum Lab, NL", "I_MAIN")
            add_row(conn, "p_d2", "a2", "TU Delft Quantum Lab, NL", "I_MAIN")
            add_row(conn, "p_d3", "a3", "TU Delft Quantum Lab, NL", "I_DUP")
            add_row(conn, "p_d4", "a4", "TU Delft Quantum Lab, NL", "I_DUP")
            conn.commit()
            got = known_strings(conn)
        self.assertNotIn("bogus single hit lab nowhere", got)
        self.assertEqual(got.get("tu delft quantum lab nl"), ["I_MAIN"])


class Recover(unittest.TestCase):
    def setUp(self):
        _env.fresh_staging()
        with get_staging_connection() as conn:
            for i in range(3):
                add_row(conn, f"p{i}", "a", "Helios Systems, Boulder, CO", "I1")
            add_row(conn, "p10", "x", None, None, ["Helios Systems, Boulder, CO"])                       # same string
            add_row(conn, "p11", "y", None, None, ["Helios Systems, Berkeley, California 94710"])        # same organization
            add_row(conn, "p12", "z", None, None, ["Somewhere Unknown Lab, Nowhere"])                    # nothing known
            conn.commit()

    def test_rows_without_an_institution_get_it_from_their_printed_string(self):
        counts = recover_affiliations(use_apis=False)
        self.assertEqual((counts["same string"], counts["same organization"]), (1, 1))
        self.assertEqual((counts["rows recovered"], counts["rows not recovered"]), (2, 1))
        with get_staging_connection() as conn:
            got = conn.execute("SELECT paper_id, inst_id, method FROM recovered_affiliations ORDER BY paper_id").fetchall()
        self.assertEqual(got, [("p10", "I1", "same string"), ("p11", "I1", "same organization")])

    def test_running_it_again_gives_the_same_table(self):
        recover_affiliations(use_apis=False)
        with get_staging_connection() as conn:
            first = conn.execute("SELECT * FROM recovered_affiliations ORDER BY 1, 2, 3").fetchall()
        recover_affiliations(use_apis=False)
        with get_staging_connection() as conn:
            self.assertEqual(conn.execute("SELECT * FROM recovered_affiliations ORDER BY 1, 2, 3").fetchall(), first)

    def test_all_segment_matching_recovers_department_prefixed_affiliations(self):
        with get_staging_connection() as conn:
            conn.execute(
                "INSERT INTO institutions (inst_id, display_name, location_code) VALUES ('I2', 'University of Bristol', 'GB')"
            )
            # Single-word known segment-0 org ("Quantum") must not match as a later segment of an unrelated string.
            for i in range(3):
                add_row(conn, f"pq{i}", "aq", "Quantum, University of Mainz, Germany", "I_MAINZ")
            add_row(conn, "p20", "a1", None, None, ["1Department of Physics, Helios Systems, Boulder, CO"])
            add_row(conn, "p21", "a2", None, None, ["School of Physics, University of Bristol, Bristol, UK"])
            add_row(conn, "p22", "a3", None, None, ["Startup Corp, Quantum, Boston, MA, USA"])
            conn.commit()
        recover_affiliations(use_apis=False)
        with get_staging_connection() as conn:
            got = dict(conn.execute(
                "SELECT paper_id, inst_id FROM recovered_affiliations WHERE paper_id IN ('p20', 'p21', 'p22')"
            ).fetchall())
        self.assertEqual(got, {"p20": "I1", "p21": "I2"})

    def test_curated_alias_branches_follow_the_location_the_affiliation_names(self):
        with get_staging_connection() as conn:
            conn.executemany(
                "INSERT INTO institutions (inst_id, ror, display_name, location_code) VALUES (?, ?, ?, ?)",
                [
                    ("I_QUS", "03ssvsv78", "Quantinuum (United States)", "US"),
                    ("I_QUK", "0507j3z22", "Quantinuum (United Kingdom)", "GB"),
                ],
            )
            add_row(conn, "p30", "a1", None, None, ["Honeywell Quantum Solutions, Broomfield, CO, USA"])
            add_row(conn, "p31", "a2", None, None, ["Quantinuum, Partnership House, Cambridge, UK"])
            add_row(conn, "p32", "a3", None, None, ["Quantinuum, 303 S. Technology Ct., Broomfield, CO, USA"])
            conn.commit()
        with tempfile.TemporaryDirectory() as td:
            alias_file = Path(td) / "aliases.json"
            alias_file.write_text(json.dumps({
                "aliases": {
                    "honeywell quantum solutions": {"ror": "03ssvsv78", "inst_id": "I_QUS"},
                    "quantinuum": {"branches": [{"ror": "03ssvsv78"}, {"ror": "0507j3z22"}]},
                }
            }), encoding="utf-8")
            counts = recover_affiliations(use_apis=False, aliases_path=alias_file)
        self.assertEqual(counts.get("alias"), 3)
        with get_staging_connection() as conn:
            got = dict(conn.execute(
                "SELECT paper_id, inst_id FROM recovered_affiliations WHERE paper_id IN ('p30', 'p31', 'p32')"
            ).fetchall())
        self.assertEqual(got, {"p30": "I_QUS", "p31": "I_QUK", "p32": "I_QUS"})

    def test_alias_branches_fall_back_to_the_printed_city_until_their_locations_are_known(self):
        # Made-up names and user-assigned codes.
        with get_staging_connection() as conn:
            add_row(conn, "pg0", "ag0", None, None, ["Gamma Systems, Beta City, Beta Land"])  # the second branch's city
            add_row(conn, "pg1", "ag1", None, None, ["Gamma Systems, Alpha Land"])            # no city: the first branch
            conn.commit()
        aliases = {"aliases": {"gamma systems": {"branches": [
            {"inst_id": "Q_GAMMA_A", "name": "Gamma Systems", "city": "Alpha City"},
            {"inst_id": "Q_GAMMA_B", "name": "Gamma Systems B", "city": "Beta City"},
        ]}}}
        table = {"alpha land": "XA", "beta land": "XB"}
        with tempfile.TemporaryDirectory() as td, \
                mock.patch("pipeline.core.institutions._location_name_map", return_value=table):
            alias_file = Path(td) / "aliases.json"
            alias_file.write_text(json.dumps(aliases), encoding="utf-8")
            recover_affiliations(use_apis=False, aliases_path=alias_file)
            locate_unregistered_institutions()
            with get_staging_connection() as conn:
                add_row(conn, "pg2", "ag2", None, None, ["Gamma Systems, Beta Land"])  # no city: the branch now placed in XB
                conn.commit()
            recover_affiliations(use_apis=False, aliases_path=alias_file)
        with get_staging_connection() as conn:
            got = dict(conn.execute("SELECT paper_id, inst_id FROM recovered_affiliations WHERE paper_id LIKE 'pg%'").fetchall())
        self.assertEqual(got, {"pg0": "Q_GAMMA_B", "pg1": "Q_GAMMA_A", "pg2": "Q_GAMMA_B"})

    def test_unregistered_institutions_take_the_location_most_of_their_affiliations_name(self):
        # Made-up names and user-assigned codes: the rule counts what the printed affiliations say.
        with get_staging_connection() as conn:
            conn.execute("INSERT INTO institutions (inst_id, display_name, location_code) VALUES ('Q_BETA', 'Beta Labs', 'XC')")
            for i, string in enumerate([
                "Alpha Devices, Example City, Alpha Land",
                "Alpha Devices, Alpha Land",
                "Alpha Devices, Beta Land",
                "Alpha Devices",            # names no location: does not count
                "Beta Labs, Alpha Land",
                "Beta Labs, Beta Land",
            ]):
                add_row(conn, f"pz{i}", f"az{i}", None, None, [string])
            conn.commit()
        aliases = {"aliases": {
            "alpha devices": {"inst_id": "Q_ALPHA", "name": "Alpha Devices"},
            "beta labs": {"inst_id": "Q_BETA", "name": "Beta Labs"},
        }}
        table = {"alpha land": "XA", "beta land": "XB"}
        with tempfile.TemporaryDirectory() as td, \
                mock.patch("pipeline.core.institutions._location_name_map", return_value=table):
            alias_file = Path(td) / "aliases.json"
            alias_file.write_text(json.dumps(aliases), encoding="utf-8")
            recover_affiliations(use_apis=False, aliases_path=alias_file)
            changed = locate_unregistered_institutions()
        with get_staging_connection() as conn:
            codes = dict(conn.execute("SELECT inst_id, location_code FROM institutions WHERE inst_id LIKE 'Q_%'").fetchall())
        # A strict majority of the rows that name a location decides; a tie leaves no code, replacing a stored one.
        self.assertEqual(codes, {"Q_ALPHA": "XA", "Q_BETA": None})
        self.assertEqual(changed, 2)

    def test_secondary_affiliation_recovery_adds_missed_second_org_without_duplicating_existing(self):
        with get_staging_connection() as conn:
            conn.executemany(
                "INSERT INTO institutions (inst_id, display_name, location_code, canonical_inst_id) VALUES (?, ?, ?, ?)",
                [
                    ("I1", "Helios Systems", "US", None),
                    ("I2", "University of Seville", "ES", None),
                    ("I2_ALIAS", "Universidad de Sevilla Old", "ES", "I2"),
                    ("I3", "Instituto Carlos I de Fisica Teorica", "ES", None),
                ],
            )
            for i in range(3):
                add_row(conn, f"pa{i}", "aa", "Sevilla Alias Lab, Spain", "I2_ALIAS")
            # Row 1: duplicate phrasing of already-matched University of Seville -> should not add anything.
            add_row(
                conn, "p40", "a1",
                "Department of Physics, University of Seville, Spain", "I2",
                [
                    "Department of Physics, University of Seville, Spain",
                    "Dept. of Physics & Astronomy, University of Seville, 41012 Sevilla, Spain",
                ],
            )
            # Row 2: matched University of Seville, missed Helios Systems -> should recover I1.
            add_row(
                conn, "p41", "a2",
                "University of Seville, Spain", "I2",
                [
                    "University of Seville, Spain",
                    "Helios Systems, Boulder, CO",
                ],
            )
            # Row 3: matched I2, second string maps to I2_ALIAS whose canonical_inst_id = I2 -> must skip.
            add_row(
                conn, "p42", "a3",
                "University of Seville, Spain", "I2",
                [
                    "University of Seville, Spain",
                    "Sevilla Alias Lab, Spain",
                ],
            )
            conn.commit()
        counts = recover_secondary_affiliations()
        self.assertEqual(counts.get("secondary rows recovered"), 1)
        with get_staging_connection() as conn:
            got = conn.execute(
                "SELECT paper_id, author_id, inst_id, method FROM recovered_affiliations WHERE paper_id IN ('p40', 'p41', 'p42')"
            ).fetchall()
        self.assertEqual(got, [("p41", "a2", "I1", "secondary: same string")])

    def test_pseudo_affiliation_denylist_and_hal_deduplication(self):
        self.assertTrue(is_pseudo_affiliation("Nature Physics https://www.nature.com/naturephysics"))
        self.assertTrue(is_pseudo_affiliation("https://www.science.org/journal/science"))
        self.assertTrue(is_pseudo_affiliation("   "))
        self.assertFalse(is_pseudo_affiliation("Department of Physics, ETH Zurich, Switzerland"))

        hal_reordered = deduplicate_affiliation_strings([
            "Department of Mathematics and Computer Science, Technische Universiteit Eindhoven, 5612 AZ Eindhoven, The Netherlands",
            "Department of Mathematics and Computer Science, Technische Universiteit Eindhoven, Eindhoven, 5612 AZ, The Netherlands",
            "Nature Physics https://www.nature.com/naturephysics",
        ])
        self.assertEqual(len(hal_reordered), 1)

        hal_amp_postcode = deduplicate_affiliation_strings([
            "Centre for Quantum Photonics, H. H. Wills Physics Laboratory & Department of Electrical and Electronic Engineering, University of Bristol, Bristol, BS8 1UB, UK",
            "Centre for Quantum Photonics, H. H. Wills Physics Laboratory and Department of Electrical and Electronic Engineering, University of Bristol, Bristol, UK",
        ])
        self.assertEqual(len(hal_amp_postcode), 1)

        distinct_pair = deduplicate_affiliation_strings([
            "Universidad de Sevilla, Departamento de Física Aplicada II, E-41012 Sevilla, Spain and Instituto Carlos I de Física Teórica y Computacional, E-41012 Sevilla, Spain",
            "Instituto Carlos I de Física Teórica y Computacional",
        ])
        self.assertEqual(len(distinct_pair), 2)

    def test_curated_aliases_cover_new_qist_orgs_corporate_commas_and_skip_journal_urls(self):
        samples = [
            ("p_qctrl", ["Q-CTRL, Sydney, NSW, Australia"], "Q_QCTRL"),
            ("p_qci", ["Quantum Circuits, Inc., New Haven, CT, USA"], "Q_QUANTUM_CIRCUITS"),
            ("p_qunnect", ["Qunnect Inc., 141 Flushing Ave, Ste 1110, Brooklyn, New York 11205, USA"], "Q_QUNNECT"),
            ("p_eeroq", ["EeroQ Corporation, Chicago, Illinois, 60651, USA"], "Q_EEROQ"),
            ("p_lps", ["Laboratory for Physical Sciences, 8050 Greenmead Drive, College Park, MD 20740, USA"], "Q_LPS"),
            ("p_hqs", ["HQS Quantum Simulations GmbH, Rintheimer Str. 23, 76131 Karlsruhe, Germany"], "Q_HQS"),
            ("p_qvil", ["Quantum Valley Ideas Laboratories, 485 Wes Graham Way, Waterloo, Ontario, Canada"], "Q_QVIL"),
            ("p_qart", ["Quantum Art, Ness Ziona 7403682, Israel"], "Q_QUANTUM_ART"),
            ("p_qcw", ["QC Ware Corporation, Palo Alto, California 94301, USA"], "Q_QCWARE"),
            ("p_hcl", ["Hitachi Cambridge Laboratory, J. J. Thomson Avenue, Cambridge CB3 0HE, UK"], "Q_HITACHI_CAMBRIDGE"),
            ("p_qphox", ["QphoX B.V., Delft, The Netherlands"], "Q_QPHOX"),
            ("p_oxion", ["Oxford Ionics, Oxford OX5 1PF, United Kingdom"], "Q_OXFORD_IONICS"),
            ("p_eleq", ["eleQtron GmbH, Heeserstr. 5, 57072 Siegen, Germany"], "Q_ELEQTRON"),
            ("p_iiiv", ["III-V Lab, Campus Polytechnique, Palaiseau cedex 91767, France"], "ROR_0509ggw88"),
            ("p_ligo", ["LIGO Hanford Observatory, Richland, WA, USA"], "Q_LIGO_HANFORD"),
            ("p_isc", ["National Key Laboratory of Security Communication, Institute of Southwestern Communication, Chengdu 610041, China"], "Q_ISC_CHENGDU"),
            ("p_kipu", ["Kipu Quantum GmbH, Greifswalderstrasse 226, 10405 Berlin, Germany"], "Q_KIPU_QUANTUM"),
            ("p_algo", ["Algorithmiq Ltd, Kanavakatu 3C, 00160, Helsinki, Finland"], "Q_ALGORITHMIQ"),
            ("p_phot", ["Photonic Inc., Coquitlam, BC, Canada"], "Q_PHOTONIC_INC"),
            ("p_quix", ["QuiX Quantum B.V., Hengelosestraat 500, 7521 AN Enschede, The Netherlands"], "Q_QUIX_QUANTUM"),
            ("p_orca", ["ORCA Computing Ltd., London W2 6LA, United Kingdom"], "Q_ORCA_COMPUTING"),
            ("p_zgc", ["Zhongguancun Laboratory, Beijing, China"], "Q_ZGC_LAB"),
            ("p_hh", ["Hon Hai Quantum Computing Research Center, Taipei, Taiwan"], "I4210108919"),
            ("p_ino", ["CNR-INO, Sede Secondaria di Pisa, 56124 Pisa, Italy"], "I4210120496"),
            ("p_pqc_at", ["Parity Quantum Computing GmbH, A-6020 Innsbruck, Austria"], "Q_PARITYQC"),
            ("p_pqc_de", ["Parity Quantum Computing Germany GmbH, 20095 Hamburg, Germany"], "Q_PARITYQC_DE"),
            ("p_planqc", ["PlanQC GmbH, Lichtenbergstraße 8, 85748 Garching, Germany"], "Q_PLANQC"),
        ]
        with get_staging_connection() as conn:
            for pid, strings, _ in samples:
                add_row(conn, pid, "a1", None, None, strings)
            add_row(conn, "p_staff", "a1", None, None, ["Nature Physics https://www.nature.com/naturephysics"])
            conn.commit()
        real_aliases = Path(__file__).resolve().parents[2] / "data/institution_aliases.json"
        recover_affiliations(use_apis=False, aliases_path=real_aliases)
        locate_unregistered_institutions()  # the alias file holds no location codes; printed affiliations give them
        with get_staging_connection() as conn:
            got = dict(conn.execute("SELECT paper_id, inst_id FROM recovered_affiliations").fetchall())
            iiiv_row = conn.execute(
                "SELECT ror, location_code FROM institutions WHERE inst_id = 'ROR_0509ggw88'"
            ).fetchone()
            located = dict(conn.execute(
                "SELECT inst_id, location_code FROM institutions WHERE inst_id IN ('Q_QCTRL', 'Q_PARITYQC', 'Q_PARITYQC_DE')"
            ).fetchall())
        for pid, _, expected_inst in samples:
            self.assertEqual(got.get(pid), expected_inst, f"Alias mismatch for {pid}")
        self.assertNotIn("p_staff", got)
        self.assertEqual(iiiv_row, ("0509ggw88", "FR"))  # no ROR profile offline, so its own affiliation places it
        self.assertEqual(located, {"Q_QCTRL": "AU", "Q_PARITYQC": "AT", "Q_PARITYQC_DE": "DE"})

    def test_exploded_anomalous_affiliation_recovery_prefers_clean_strings_and_blocks_raw_explosion(self):
        distinct_bogus = [f"Institute {chr(65 + j)}alpha, City{chr(65 + j)}, Zone" for j in range(16)]
        with get_staging_connection() as conn:
            # P_EXP_CLEAN: 16 spurious institutions, but Crossref supplied clean_affiliation_strings -> recover I1.
            for k in range(16):
                add_row(
                    conn, "P_EXP_CLEAN", "A1", distinct_bogus[k], f"I_BOGUS_{k}",
                    strings=distinct_bogus,
                    clean_strings=["Helios Systems, Boulder, CO"],
                )
            # P_EXP_RAW: 16 spurious institutions, no clean_affiliation_strings, and 17 distinct raw strings -> must not recover.
            for k in range(16):
                add_row(
                    conn, "P_EXP_RAW", "A2", distinct_bogus[k], f"I_BOGUS_{k}",
                    strings=["Helios Systems, Boulder, CO", *distinct_bogus],
                    clean_strings=None,
                )
            conn.commit()
        self.assertEqual(quarantine_exploded_affiliations(max_institutions=15), 2)
        counts = recover_affiliations(use_apis=False)
        self.assertEqual(counts.get("anomalous rows recovered"), 1)
        self.assertEqual(counts.get("anomalous rows not recovered"), 1)
        with get_staging_connection() as conn:
            got = conn.execute(
                "SELECT paper_id, author_id, inst_id, method FROM recovered_affiliations WHERE paper_id LIKE 'P_EXP_%'"
            ).fetchall()
        self.assertEqual(got, [("P_EXP_CLEAN", "A1", "I1", "anomaly: same string")])

    def test_email_stripping_crossref_rors_email_domain_and_paper_context_recovery(self):
        ror_client.load_ror_dump_records([
            {
                "id": "https://ror.org/05qj0n416",
                "status": "active",
                "names": [{"value": "Xanadu Quantum Technologies", "types": ["ror_display"]}],
                "locations": [{"geonames_details": {"country_code": "CA", "name": "Toronto", "lat": 43.65, "lng": -79.38}}],
                "domains": ["xanadu.ai"],
            },
            {
                "id": "https://ror.org/054hmd463",
                "status": "active",
                "names": [{"value": "Toshiba (United Kingdom)", "types": ["ror_display"]}],
                "locations": [{"geonames_details": {"country_code": "GB", "name": "Cambridge", "lat": 52.20, "lng": 0.12}}],
                "domains": ["crl.toshiba.co.uk"],
            },
            {
                "id": "https://ror.org/042nb2s44",
                "status": "active",
                "types": ["education"],
                "names": [
                    {"value": "Massachusetts Institute of Technology", "types": ["ror_display"]},
                    {"value": "MIT", "types": ["acronym"]},
                ],
                "locations": [{"geonames_details": {"country_code": "US", "name": "Cambridge", "lat": 42.36, "lng": -71.09}}],
                "domains": ["mit.edu"],
            },
            {
                "id": "https://ror.org/01crx0001",
                "status": "active",
                "names": [{"value": "Crossref Direct Lab", "types": ["ror_display"]}],
                "locations": [{"geonames_details": {"country_code": "CH", "name": "Zurich"}}],
            },
        ], source="test")

        with get_staging_connection() as conn:
            conn.executemany(
                "INSERT INTO institutions (inst_id, ror, display_name, location_code) VALUES (?, ?, ?, ?)",
                [
                    ("I_XAN", "05qj0n416", "Xanadu Quantum Technologies (Canada)", "CA"),
                    ("I_TOSH_UK", "054hmd463", "Toshiba (United Kingdom)", "GB"),
                    ("I_MIT", "042nb2s44", "Massachusetts Institute of Technology", "US"),
                    ("I_UMASS_A", "0072zz521", "University of Massachusetts Amherst", "US"),
                    ("I_UCB", "01an7q238", "University of California, Berkeley", "US"),
                    ("I_STAN", "00f54p054", "Stanford University", "US"),
                ],
            )
            # 1. Email stripped from normalized(): matches existing "Helios Systems, Boulder, CO" via same string.
            add_row(conn, "p_em_same", "a1", None, None, ["Helios Systems, Boulder, CO. alice@example.org"])
            # 2. Direct CC0 Crossref clean_affiliation_rors (even when raw string is noisy & ROR not yet in staging).
            add_row(conn, "p_cr_ror", "a1", None, None, ["Unparseable Lab String"], clean_rors=["https://ror.org/01crx0001"])
            # 3. Email-domain -> ROR domains tier (xanadu.ai, crl.toshiba.co.uk), while blocking gmail & mismatched startup.
            add_row(conn, "p_dom_xan", "a1", None, None, ["Xanadu Lab, Toronto, Canada; bob@xanadu.ai"])
            add_row(conn, "p_dom_crl", "a1", None, None, ["Cambridge Research Laboratory, Cambridge, UK. dev@crl.toshiba.co.uk"])
            add_row(conn, "p_dom_gmail", "a1", None, None, ["Freelance Researcher, Rome, Italy. joe@gmail.com"])
            add_row(conn, "p_dom_bad", "a1", None, None, ["Totally Unrelated Startup Inc., Austin, TX, USA. alumni@mit.edu"])
            # 4. Paper-context disambiguation:
            #    (a) Bare department with unanimous coauthor institution -> recovers I_MIT.
            add_row(conn, "p_ctx_dept", "a_co", "MIT, Cambridge, MA, USA", "I_MIT")
            add_row(conn, "p_ctx_dept", "a_miss", None, None, ["Department of Physics"])
            #    (b) Bare department with 2 distinct coauthor institutions -> ambiguous, stays unrecovered.
            add_row(conn, "p_ctx_ambig", "a_c1", "MIT, USA", "I_MIT")
            add_row(conn, "p_ctx_ambig", "a_c2", "Stanford University, USA", "I_STAN")
            add_row(conn, "p_ctx_ambig", "a_miss", None, None, ["Department of Physics"])
            #    (c) Bare department + named unknown college -> must not inherit coauthor's MIT.
            add_row(conn, "p_ctx_named", "a_co", "MIT, USA", "I_MIT")
            add_row(conn, "p_ctx_named", "a_miss", None, None, ["Department of Physics, Unknown Local College, USA"])
            #    (d) Ambiguous multi-campus umbrella ("University of Massachusetts") with coauthor at UMass Amherst + MIT -> recovers I_UMASS_A.
            add_row(conn, "p_ctx_umb", "a_c1", "University of Massachusetts Amherst, USA", "I_UMASS_A")
            add_row(conn, "p_ctx_umb", "a_c2", "MIT, USA", "I_MIT")
            add_row(conn, "p_ctx_umb", "a_miss", None, None, ["Department of Physics, University of Massachusetts, USA"])
            #    (e) Contradicting campus ("University of California, Santa Cruz") must not map to coauthor's UC Berkeley.
            add_row(conn, "p_ctx_badcamp", "a_c1", "UC Berkeley, USA", "I_UCB")
            add_row(conn, "p_ctx_badcamp", "a_miss", None, None, ["University of California, Santa Cruz, CA, USA"])
            conn.commit()

        # Pass an empty alias file so email-domain & paper-context tiers are exercised directly.
        with tempfile.TemporaryDirectory() as td:
            empty_aliases = Path(td) / "empty.json"
            empty_aliases.write_text(json.dumps({"aliases": {}}), encoding="utf-8")
            counts = recover_affiliations(use_apis=False, aliases_path=empty_aliases)

        self.assertGreaterEqual(counts.get("crossref ror", 0), 1)
        self.assertEqual(counts.get("email domain ror"), 2)
        self.assertEqual(counts.get("paper context"), 2)
        with get_staging_connection() as conn:
            rows = conn.execute(
                "SELECT paper_id, inst_id, raw_string, method FROM recovered_affiliations WHERE paper_id LIKE 'p_%'"
            ).fetchall()
        by_pid = {pid: (inst, raw_s, method) for pid, inst, raw_s, method in rows}
        self.assertEqual(by_pid["p_em_same"][0], "I1")
        self.assertEqual(by_pid["p_em_same"][2], "same string")
        self.assertNotIn("@", by_pid["p_em_same"][1])
        self.assertEqual(by_pid["p_cr_ror"][0], "ROR_01crx0001")
        self.assertEqual(by_pid["p_cr_ror"][2], "crossref ror")
        self.assertEqual(by_pid["p_dom_xan"][0], "I_XAN")
        self.assertEqual(by_pid["p_dom_xan"][2], "email domain ror")
        self.assertNotIn("@", by_pid["p_dom_xan"][1])
        self.assertEqual(by_pid["p_dom_crl"][0], "I_TOSH_UK")
        self.assertEqual(by_pid["p_dom_crl"][2], "email domain ror")
        self.assertNotIn("@", by_pid["p_dom_crl"][1])
        self.assertNotIn("p_dom_gmail", by_pid)
        self.assertNotIn("p_dom_bad", by_pid)
        self.assertEqual(by_pid["p_ctx_dept"][0], "I_MIT")
        self.assertEqual(by_pid["p_ctx_dept"][2], "paper context")
        self.assertNotIn("p_ctx_ambig", by_pid)
        self.assertNotIn("p_ctx_named", by_pid)
        self.assertEqual(by_pid["p_ctx_umb"][0], "I_UMASS_A")
        self.assertEqual(by_pid["p_ctx_umb"][2], "paper context")
        self.assertNotIn("p_ctx_badcamp", by_pid)


class RorMatchingAndExplosionTests(unittest.TestCase):
    def setUp(self):
        _env.fresh_staging()
        _env.fresh_cache()

    def test_ror_org_verification_handles_articles_lab_abbrev_and_rejects_mismatches(self):
        ut_austin = {
            "id": "https://ror.org/00hj54h04",
            "status": "active",
            "names": [{"value": "The University of Texas at Austin", "types": ["ror_display"]}],
            "locations": [{"geonames_details": {"country_code": "US"}}],
        }
        zhejiang_lab = {
            "id": "https://ror.org/05m30z097",
            "status": "active",
            "names": [{"value": "Zhejiang Laboratory", "types": ["ror_display"]}],
            "locations": [{"geonames_details": {"country_code": "CN"}}],
        }
        beijing_water = {
            "id": "https://ror.org/01water00",
            "status": "active",
            "names": [{"value": "Beijing Institute of Water", "types": ["ror_display"]}],
            "locations": [{"geonames_details": {"country_code": "CN"}}],
        }
        mit = {
            "id": "https://ror.org/042nb2s44",
            "status": "active",
            "names": [
                {"value": "Massachusetts Institute of Technology", "types": ["ror_display"]},
                {"value": "MIT", "types": ["acronym"]},
            ],
            "locations": [{"geonames_details": {"country_code": "US"}}],
        }
        self.assertTrue(_ror_org_matches_string(ut_austin, "Department of Physics, University of Texas at Austin, TX, USA"))
        self.assertTrue(_ror_org_matches_string(zhejiang_lab, "Zhejiang Lab, Hangzhou 311100, China"))
        self.assertFalse(_ror_org_matches_string(zhejiang_lab, "Zhejiang University, Hangzhou, China"))
        self.assertFalse(_ror_org_matches_string(beijing_water, "Beijing Academy of Quantum Information Sciences, China"))
        self.assertTrue(_ror_org_matches_string(mit, "MIT, Cambridge, MA, USA"))
        self.assertFalse(_ror_org_matches_string(mit, "MIT, Munich, Germany"))

    def test_ror_choice_uses_offline_dump_without_http(self):
        ror_client.load_ror_dump_records([
            {
                "id": "https://ror.org/042nb2s44",
                "status": "active",
                "names": [
                    {"value": "Massachusetts Institute of Technology", "types": ["ror_display"]},
                    {"value": "MIT", "types": ["acronym"]},
                ],
                "locations": [{"geonames_details": {"country_code": "US", "name": "Cambridge", "lat": 42.36, "lng": -71.09}}],
            },
        ], source="test")
        with mock.patch.object(ror_client, "match_affiliation") as mocked_http:
            self.assertEqual(_ror_choice("Department of Physics, Massachusetts Institute of Technology, USA", use_apis=False), "042nb2s44")
            self.assertEqual(_ror_choice("MIT, Cambridge, MA, USA", use_apis=False), "042nb2s44")
            self.assertIsNone(_ror_choice("MIT, Berlin, Germany", use_apis=False))
            mocked_http.assert_not_called()

    def test_quarantine_exploded_affiliations_flags_above_threshold_only(self):
        with get_staging_connection() as conn:
            # 16 institutions -> quarantined
            for i in range(16):
                add_row(conn, "P_BOOM", "A_BOOM", f"Inst {i}", f"I{i}")
            # 14 institutions -> legitimate multi-UMR author, kept untouched
            for i in range(14):
                add_row(conn, "P_OK", "A_OK", f"Inst {i}", f"I{i}")
            conn.commit()
        n = quarantine_exploded_affiliations(max_institutions=15)
        self.assertEqual(n, 1)
        with get_staging_connection() as conn:
            got = conn.execute("SELECT paper_id, author_id, institution_count FROM anomalous_affiliations").fetchall()
        self.assertEqual(got, [("P_BOOM", "A_BOOM", 16)])

    def test_alias_resolution_prefers_authoritative_ror_metadata_and_bare_dept_uses_cldr_subdivisions(self):
        from pipeline.stages.affiliations import _resolve_alias_entry, is_bare_department

        ror_client.load_ror_dump_records([
            {
                "id": "https://ror.org/099auth01",
                "status": "active",
                "names": [{"value": "Authoritative ROR Name", "types": ["ror_display"]}],
                "locations": [{"geonames_details": {"country_code": "JP", "name": "Tokyo"}}],
            },
        ], source="test")
        with get_staging_connection() as conn:
            inst_id = _resolve_alias_entry(
                conn,
                {"ror": "099auth01", "inst_id": "I_AUTH", "name": "Stale Fallback Name", "location_code": "US"},
                "Authoritative ROR Name, Tokyo, Japan",
                {},
                None,
                False,
            )
            row = conn.execute("SELECT display_name, location_code FROM institutions WHERE inst_id = ?", (inst_id,)).fetchone()
        self.assertEqual(inst_id, "I_AUTH")
        self.assertEqual(row, ("Authoritative ROR Name", "JP"))

        self.assertTrue(is_bare_department("Department of Physics, MD, USA"))
        self.assertTrue(is_bare_department("Department of Physics, NSW, Australia"))
        self.assertTrue(is_bare_department("Department of Physics, ON, Canada"))
        self.assertFalse(is_bare_department("Department of Physics, Unknown Local College, Australia"))


if __name__ == "__main__":
    unittest.main()
