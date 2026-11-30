import collections
import json
import re
import unittest
from unittest import mock

import _env

_env.init()
from pipeline.core import location_names, institutions
from pipeline.db.connection import get_staging_connection


def entry(rows, institution_count):
    return [rows, {f"I{i}" for i in range(institution_count)}]


def cldr(*parts):
    return json.loads(location_names.CLDR_ROOT.joinpath(*parts).read_text(encoding="utf-8"))


class StandardNamesTests(unittest.TestCase):
    def test_standard_names_from_cldr_and_iso_codes(self):
        table = location_names.standard_names(institutions._norm_tokens_str)
        self.assertEqual(table["united states"], "US")
        self.assertEqual(table["usa"], "US")  # ISO alpha-3 code
        self.assertEqual(table["uae"], "AE")  # three-word initialism
        self.assertEqual(table["trinidad and tobago"], table["trinidad tobago"])  # "&" normalized both ways
        self.assertEqual(table["unitedstates"], "US")  # space-collapsed form
        self.assertEqual(set(location_names.standard_names(institutions._norm_tokens_str, {"US"}).values()), {"US"})
        labels = location_names._location_labels()
        containment = cldr("cldr-core", "supplemental", "subdivisionContainment.json")["supplemental"]["subdivisionContainment"]
        for code in labels:
            for sub in containment.get(code, {}).get("_contains", ()):
                if sub.startswith(code.lower()) and re.fullmatch(r"[a-z]{2,3}", sub[2:]):
                    self.assertIn(sub[2:], location_names.subdivision_codes(code), sub)

    def test_locations_are_leaf_regions_under_world_with_a_numeric_code(self):
        containment = cldr("cldr-core", "supplemental", "territoryContainment.json")["supplemental"]["territoryContainment"]
        mappings = location_names._code_mappings()
        names = cldr("cldr-localenames-full", "main", "en", "territories.json")["main"]["en"]["localeDisplayNames"]["territories"]
        parents = collections.defaultdict(set)
        for group, data in containment.items():
            if not group.endswith("-status-deprecated"):
                for child in data.get("_contains", ()):
                    parents[child].add(group)

        def under_world(code):
            seen, stack = set(), [code]
            while stack:
                for parent in parents.get(stack.pop(), ()):
                    if parent not in seen:
                        seen.add(parent)
                        stack.append(parent)
            return "001" in seen

        reasons = collections.Counter()
        included = set(location_names._location_labels())
        for code in (k for k in names if re.fullmatch(r"[A-Z]{2}", k)):
            numeric, grouping, world = bool(mappings.get(code, {}).get("_numeric")), code in containment, under_world(code)
            self.assertEqual(code in included, numeric and not grouping and world, code)
            reasons.update(r for r, applies in (("numeric", not numeric), ("grouping", grouping), ("world", not world)) if applies)
        self.assertEqual(set(reasons), {"numeric", "grouping", "world"})  # each filter excludes at least one code

    def test_phrases_of_three_letters_or_fewer_only_match_a_whole_segment(self):
        self.assertTrue(location_names.is_short("usa"))
        self.assertTrue(location_names.is_short("u k"))
        self.assertFalse(location_names.is_short("united states"))
        table = {"usa": "US", "united states": "US"}
        self.assertEqual(institutions._match_segment_location("USA", table), "US")
        self.assertEqual(institutions._match_segment_location("Cambridge MA 02139 USA", table), "US")
        self.assertIsNone(institutions._match_segment_location("Faculty of Medicine USA", table))


class LearnTests(unittest.TestCase):
    def test_corpus_confirms_drops_and_learns_names(self):
        standard = {"alpha": "XC", "beta": "XD"}
        obs = location_names.Observations()
        obs.seen["alpha"] = {"XD": entry(30, 8)}               # contradicted standard name -> dropped
        obs.seen["beta"] = {"XD": entry(30, 8)}                # confirmed standard name -> kept
        obs.tails["gamma union"] = {"XC": entry(30, 8)}        # frequent final segment across many institutions
        obs.tails["solo laboratory"] = {"XC": entry(30, 1)}    # too few institutions
        obs.tails["busy network"] = {"XC": entry(30, 8)}       # mostly non-final
        obs.middles["busy network"] = 200
        obs.tails["de"] = {"XC": entry(30, 8)}                 # collides with another ISO code
        obs.tails["north gamma"] = {"XD": entry(40, 9)}        # more frequent longer tail for XD
        obs.tails["gamma"] = {"XC": entry(25, 8)}              # suffix of a more frequent conflicting tail -> skipped
        table, dropped = location_names.learn(obs, standard)
        self.assertEqual(dropped, ["alpha"])
        self.assertNotIn("alpha", table)
        self.assertEqual(table["beta"], "XD")
        self.assertEqual(table["gamma union"], "XC")
        self.assertEqual(table["north gamma"], "XD")
        for refused in ("solo laboratory", "busy network", "de", "gamma"):
            self.assertNotIn(refused, table)

    def test_fallback_subdivisions_and_postal_prefixes(self):
        obs = location_names.Observations()
        obs.subdivisions["northern province"] = {"XC": entry(30, 6)}
        obs.subdivisions["physics institute"] = {"XC": entry(30, 6)}  # excluded as an org-type word
        obs.postal_prefixes[("QM", "20")] = {"XC": entry(12, 4)}
        obs.postal_prefixes[("QNN", "20")] = {"XD": entry(12, 4)}
        obs.postal_prefixes[("XC", "80")] = {"XC": entry(12, 4)}      # not a subdivision code of XC
        obs.postal_prefixes[("QM", "69")] = {"XD": entry(12, 4)}      # a subdivision code of another location
        obs.postal_prefixes[("QZZ", "75")] = {"XC": entry(12, 4)}     # not a subdivision code at all
        with mock.patch.object(location_names, "_subdivision_codes", return_value={"XC": frozenset({"qm"}), "XD": frozenset({"qnn"})}):
            subdivisions, postal = location_names.learn_fallbacks(
                obs, {}, excluded_words=frozenset(institutions.ORG_TYPE_FAMILIES),
            )
        self.assertEqual(subdivisions, {"northern province": "XC"})
        self.assertEqual(postal, {("QM", "20"): "XC", ("QNN", "20"): "XD"})

    def test_too_few_rows_or_too_little_agreement_teach_nothing(self):
        obs = location_names.Observations()
        obs.tails["few rows"] = {"XC": entry(location_names.MIN_ROWS - 1, 9)}
        obs.tails["split view"] = {"XC": entry(20, 9), "XD": entry(10, 9)}
        self.assertEqual(location_names.learn(obs, {}), ({}, []))

    def test_place_names_containing_other_location_names(self):
        known = {"alpha": "XA", "beta": "XB", "gamma": "XC"}
        places = [
            ("West Alpha", "XB"),
            ("Gamma Springs", "XA"),
            ("Alpha", "XA"),
            ("Beta Heights", "XB"),
            ("Shared Gamma Bay", "XA"),
            ("Shared Gamma Bay", "XB"),
            ("Delta", "XD"),
        ]
        self.assertEqual(
            location_names.place_names(places, institutions._norm_tokens_str, known),
            {"west alpha": "XB", "gamma springs": "XA"},
        )


class CorpusNamesTests(unittest.TestCase):
    def setUp(self):
        _env.fresh_staging()
        self.addCleanup(institutions.forget_corpus_location_names)

    def _insert(self, institution_count, rows, tail):
        with get_staging_connection() as conn:
            conn.executemany(
                "INSERT INTO institutions (inst_id, ror, display_name, location_code) VALUES (?, ?, ?, ?)",
                [(f"I_{i}", f"0ror{i:05d}", f"Institution {i}", "XC") for i in range(institution_count)],
            )
            conn.executemany(
                "INSERT INTO authorships (paper_id, author_id, raw_affiliation_string, openalex_institution_id) VALUES (?, ?, ?, ?)",
                [(f"P_{k}", "A_1", f"Department {k}, {tail}", f"I_{k % institution_count}") for k in range(rows)],
            )
            conn.commit()
            return institutions.learn_location_names(conn)

    def test_a_small_corpus_keeps_the_standard_table(self):
        stats = self._insert(3, 30, "Gamma Union")
        self.assertEqual(stats, {"rows": 30})
        self.assertIn("united states", institutions._location_name_map())
        self.assertNotIn("gamma union", institutions._location_name_map())

    def test_a_large_corpus_teaches_the_names_it_prints_for_the_locations_it_has(self):
        stats = self._insert(6, location_names.MIN_CORPUS_ROWS + 50, "Gamma Union")
        table = institutions._location_name_map()
        self.assertEqual(table["gamma union"], "XC")
        self.assertEqual(stats["learned"], 1)
        self.assertNotIn("united states", table)
        self.assertEqual(institutions.detect_location_hint("Department of Physics, Gamma Union"), "XC")
        institutions.forget_corpus_location_names()
        self.assertIn("united states", institutions._location_name_map())


if __name__ == "__main__":
    unittest.main()
