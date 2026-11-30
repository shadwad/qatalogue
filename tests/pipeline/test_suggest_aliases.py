import json
import unittest
from pathlib import Path
from unittest import mock

import _env

_env.init()
from pipeline.clients import ror_client
from pipeline.db.connection import get_staging_connection
from pipeline.scripts import suggest_aliases


class SuggestAliasesTests(unittest.TestCase):
    def setUp(self):
        _env.fresh_staging()
        with get_staging_connection() as conn:
            conn.executemany(
                "INSERT INTO institutions (inst_id, display_name, ror, location_code) VALUES (?, ?, ?, ?)",
                [
                    ("I_KNOWN", "Known Quantum Lab", "01known01", "US"),
                    ("I_WD", "Wikidata Quantum Org", "02wdorg02", "DE"),
                ],
            )
            conn.executemany(
                "INSERT INTO papers (paper_id, title, year, venue_id, venue_name, total_authors) VALUES (?, ?, ?, ?, ?, ?)",
                [(f"P{i}", f"Paper {i}", 2025, "S4210195673", "PRX Quantum", 1) for i in range(1, 10)],
            )
            # 4 unmatched occurrences of "Known Quantum Lab" (resolvable via local ROR dump)
            # 3 unmatched occurrences of "Mystery Quantum Startup" (unresolved locally; mocked via Wikidata)
            # 3 pseudo-affiliation URLs (must be skipped)
            # 3 already-recovered rows (must be skipped)
            rows = [
                ("P1", "A1", "A1", None, "Known Quantum Lab, Boulder, USA"),
                ("P2", "A2", "A2", None, "Known Quantum Lab, USA"),
                ("P3", "A3", "A3", None, "Known Quantum Lab, Colorado, US"),
                ("P4", "A4", "A4", None, "Known Quantum Lab"),
                ("P5", "A5", "A5", None, "Mystery Quantum Startup, Munich, Germany"),
                ("P6", "A6", "A6", None, "Mystery Quantum Startup, Germany"),
                ("P7", "A7", "A7", None, "Mystery Quantum Startup, DE"),
                ("P8", "A8", "A8", None, "https://www.nature.com/nature"),
                ("P9", "A9", "A9", None, "Recovered Org, Paris, France"),
            ]
            conn.executemany(
                "INSERT INTO authorships (paper_id, author_id, openalex_author_id, openalex_institution_id, raw_affiliation_string) "
                "VALUES (?, ?, ?, ?, ?)",
                rows,
            )
            conn.execute("INSERT INTO recovered_affiliations VALUES ('P9', 'A9', 'I_KNOWN', 'Recovered Org, Paris, France', 'curated')")
            conn.commit()

        ror_client.load_ror_dump_records([
            {
                "id": "https://ror.org/01known01",
                "status": "active",
                "names": [{"value": "Known Quantum Lab", "types": ["ror_display"]}],
                "locations": [{"geonames_details": {"country_code": "US", "name": "Boulder"}}],
            }
        ], source="test")

    def test_offline_ror_suggestions_skip_pseudo_recovered_and_existing_aliases(self):
        aliases_file = Path(_env.SCRATCH) / "custom_aliases.json"
        aliases_file.write_text(json.dumps({"aliases": {"already mapped": {"ror": "09xxxxx99"}}}), encoding="utf-8")

        with get_staging_connection() as conn:
            suggestions = suggest_aliases.suggest_aliases(
                conn, top=10, min_count=3, use_wikidata=False, aliases_path=aliases_file
            )

        keys = [s["key"] for s in suggestions]
        self.assertEqual(keys, ["known quantum lab", "mystery quantum startup"])
        known = suggestions[0]
        self.assertEqual(known["count"], 4)
        self.assertEqual(known["proposal"]["ror"], "01known01")
        self.assertEqual(known["proposal"]["inst_id"], "I_KNOWN")
        self.assertEqual(known["proposal"]["source"], "ror_dump")
        self.assertIsNone(suggestions[1]["proposal"])

        formatted = suggest_aliases.format_json_suggestions(suggestions)
        self.assertEqual(
            formatted,
            {"known quantum lab": {"ror": "01known01", "inst_id": "I_KNOWN", "name": "Known Quantum Lab"}},
        )

    def test_optional_wikidata_fallback_resolves_unmatched_segment(self):
        fake_wd = {
            "ror": "02wdorg02",
            "name": "Mystery Quantum Startup",
            "wikidata_qid": "Q12345",
            "source": "wikidata",
        }
        with get_staging_connection() as conn, mock.patch.object(
            suggest_aliases, "query_wikidata_ror", return_value=fake_wd
        ) as mocked_wd:
            suggestions = suggest_aliases.suggest_aliases(conn, top=10, min_count=3, use_wikidata=True)
            mocked_wd.assert_called_once_with("Mystery Quantum Startup")

        mystery = next(s for s in suggestions if s["key"] == "mystery quantum startup")
        self.assertEqual(mystery["proposal"]["ror"], "02wdorg02")
        self.assertEqual(mystery["proposal"]["inst_id"], "I_WD")
        self.assertEqual(mystery["proposal"]["source"], "wikidata")

    def test_corporate_comma_and_later_segment_aliases_align_with_affiliations(self):
        with get_staging_connection() as conn:
            conn.executemany(
                "INSERT INTO papers (paper_id, title, year, venue_id, venue_name, total_authors) VALUES (?, ?, ?, ?, ?, ?)",
                [(f"PC{i}", f"Corp Paper {i}", 2025, "S4210195673", "PRX Quantum", 1) for i in range(1, 10)],
            )
            rows = [
                # Already aliased via corporate-comma joining ("quantum circuits inc") -> must not be flagged.
                ("PC1", "AC1", "AC1", None, "Quantum Circuits, Inc., New Haven, CT, USA"),
                ("PC2", "AC2", "AC2", None, "Quantum Circuits, Inc., USA"),
                ("PC3", "AC3", "AC3", None, "Quantum Circuits, Inc."),
                # Already aliased via later segment ("known later org") -> must not be flagged.
                ("PC4", "AC4", "AC4", None, "National Key Lab, Known Later Org, Beijing, China"),
                ("PC5", "AC5", "AC5", None, "National Key Lab, Known Later Org, China"),
                ("PC6", "AC6", "AC6", None, "National Key Lab, Known Later Org"),
                # Unmatched corporate-comma org -> should aggregate under joined key "nova photonics inc".
                ("PC7", "AC7", "AC7", None, "Nova Photonics, Inc., Boston, MA, USA"),
                ("PC8", "AC8", "AC8", None, "Nova Photonics, Inc., USA"),
                ("PC9", "AC9", "AC9", None, "Nova Photonics, Inc."),
            ]
            conn.executemany(
                "INSERT INTO authorships (paper_id, author_id, openalex_author_id, openalex_institution_id, raw_affiliation_string) "
                "VALUES (?, ?, ?, ?, ?)",
                rows,
            )
            conn.commit()

        aliases_file = Path(_env.SCRATCH) / "corp_aliases.json"
        aliases_file.write_text(
            json.dumps({
                "aliases": {
                    "quantum circuits inc": {"inst_id": "Q_QUANTUM_CIRCUITS", "name": "Quantum Circuits, Inc."},
                    "known later org": {"inst_id": "Q_LATER", "name": "Known Later Org"},
                }
            }),
            encoding="utf-8",
        )
        with get_staging_connection() as conn:
            suggestions = suggest_aliases.suggest_aliases(
                conn, top=20, min_count=3, use_wikidata=False, aliases_path=aliases_file
            )
        keys = [s["key"] for s in suggestions]
        self.assertNotIn("quantum circuits", keys)
        self.assertNotIn("quantum circuits inc", keys)
        self.assertNotIn("national key lab", keys)
        self.assertIn("nova photonics inc", keys)

    def test_scans_raw_affiliation_strings_json_array_and_deduplicates_per_authorship(self):
        with get_staging_connection() as conn:
            conn.executemany(
                "INSERT INTO papers (paper_id, title, year, venue_id, venue_name, total_authors) VALUES (?, ?, ?, ?, ?, ?)",
                [(f"PM{i}", f"Multi Paper {i}", 2025, "S4210195673", "PRX Quantum", 1) for i in range(1, 5)],
            )
            # raw_affiliation_string is NULL, while raw_affiliation_strings holds multi-affiliation JSON arrays.
            # PM1 duplicates the same org twice in the array -> must count once for (PM1, AM1), not twice.
            conn.executemany(
                "INSERT INTO authorships "
                "(paper_id, author_id, openalex_author_id, openalex_institution_id, raw_affiliation_string, raw_affiliation_strings) "
                "VALUES (?, ?, ?, NULL, ?, ?)",
                [
                    ("PM1", "AM1", "AM1", None, json.dumps(["Json Array Quantum Lab, Zurich, CH", "Json Array Quantum Lab, Switzerland"])),
                    ("PM2", "AM2", "AM2", None, json.dumps(["Json Array Quantum Lab, CH"])),
                    ("PM3", "AM3", "AM3", "Json Array Quantum Lab, Zurich", json.dumps(["Json Array Quantum Lab, Zurich"])),
                ],
            )
            conn.commit()
        with get_staging_connection() as conn:
            segs = suggest_aliases.find_unmatched_segments(conn, min_count=3, top=20, existing_aliases={})
        by_key = {s["key"]: s for s in segs}
        self.assertIn("json array quantum lab", by_key)
        self.assertEqual(by_key["json array quantum lab"]["count"], 3)

    def test_query_wikidata_ror_sanitizes_newlines_and_control_chars(self):
        captured_urls: list[str] = []

        def fake_request(url, **_kwargs):
            captured_urls.append(url)
            return {"results": {"bindings": []}}

        with mock.patch.object(suggest_aliases, "request", side_effect=fake_request):
            suggest_aliases.query_wikidata_ror('Bad\nOrg\r\t"Inject\\Test')
        self.assertEqual(len(captured_urls), 1)
        from urllib.parse import parse_qs, urlparse
        sparql = parse_qs(urlparse(captured_urls[0]).query)["query"][0]
        self.assertNotIn("\n", sparql)
        self.assertNotIn("\r", sparql)
        self.assertNotIn("\t", sparql)
        self.assertIn('"Bad Org Inject Test"@en', sparql)


if __name__ == "__main__":
    unittest.main()
