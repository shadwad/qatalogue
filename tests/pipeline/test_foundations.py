"""Tests for pipeline foundations: staging/cache migrations, shared text utilities, TTL cache store,
scope doi_prefix, offline ROR dump, recovered_affiliations wiring, and raw measure_merges author loading."""
from datetime import datetime, timedelta, timezone
import json
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

import _env

_env.init()
from pipeline.clients import cache_store, ror_client
from pipeline.core import identifiers as id_utils
from pipeline.core import text as text_utils
from pipeline.core.scope import load_scope
from pipeline.db import connection as db_conn
from pipeline.db.author_repo import build_author_records
from pipeline.db.institution_repo import get_author_inst_histories


def _sample_ror_records():
    return [
        {
            "id": "https://ror.org/05a28rw58",
            "status": "active",
            "names": [
                {"value": "ETH Zurich", "types": ["ror_display", "label"]},
                {"value": "Eidgenössische Technische Hochschule Zürich", "types": ["label"]},
                {"value": "ETHZ", "types": ["acronym"]},
            ],
            "locations": [{"geonames_details": {"country_code": "CH", "lat": 47.3769, "lng": 8.5417, "name": "Zurich"}}],
            "relationships": [{"type": "child", "id": "https://ror.org/044444444", "label": "IQE"}],
            "types": ["education"],
            "domains": ["ethz.ch"],
            "links": [
                {"type": "website", "value": "https://www.ethz.ch/en.html"},
                {"type": "wikipedia", "value": "https://en.wikipedia.org/wiki/ETH_Zurich"},
            ],
            "extra_unused_blob": {"huge": [1, 2, 3]},
        },
        {
            "id": "https://ror.org/01fake002",
            "status": "inactive",
            "names": [
                {"value": "Ørsted Lab Łódź", "types": ["ror_display"]},
            ],
            "locations": [{"geonames_details": {"country_code": "PL", "lat": 51.7592, "lng": 19.456, "name": "Lodz"}}],
            "relationships": [{"type": "successor", "id": "https://ror.org/05a28rw58", "label": "ETH Zurich"}],
            "types": ["facility"],
            "domains": ["orsted-lodz.edu.pl", "gmail.com"],
            "links": [{"type": "website", "value": "https://qutech.orsted-lodz.edu.pl/"}],
        },
    ]


class SchemaMigrationsTests(unittest.TestCase):
    def test_fresh_staging_has_new_columns_and_drops_unused_raw_affil_index(self):
        _env.fresh_staging()
        with db_conn.open_staging() as conn:
            paper_cols = {r[1] for r in conn.execute("PRAGMA table_info(papers)")}
            author_cols = {r[1] for r in conn.execute("PRAGMA table_info(authors)")}
            auth_cols = {r[1] for r in conn.execute("PRAGMA table_info(authorships)")}
            text_cols = {r[1] for r in conn.execute("PRAGMA table_info(paper_text)")}
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            indexes = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")}
        for col in ("publication_date", "first_page", "last_page", "pmid", "pmcid"):
            self.assertIn(col, paper_cols)
        self.assertIn("orcid_latin_name", author_cols)
        for col in ("raw_author_name", "clean_affiliation_strings", "author_order", "openalex_location_codes", "clean_affiliation_rors"):
            self.assertIn(col, auth_cols)
        self.assertIn("cleared_orcids", tables)
        self.assertNotIn("rejected_merges", tables)
        for col in ("work_type", "work_type_crossref", "is_retracted", "abstract_crossref",
                    "abstract_fallback", "canonical_doi", "reference_count", "referenced_works",
                    "grants", "is_erratum_crossref",
                    "crossref_fetched_at", "inspire_fetched_at", "datacite_fetched_at", "openaire_fetched_at"):
            self.assertIn(col, text_cols)
        self.assertNotIn("idx_authorships_raw_affil", indexes)
        for idx_name in (
            "idx_papers_doi",
            "idx_paper_text_canonical_doi",
            "idx_paper_text_arxiv_id",
            "idx_authorships_unique_inst",
        ):
            self.assertIn(idx_name, indexes)

    def test_authorships_null_institution_uniqueness_enforced_and_migrated(self):
        for suffix in ("", "-wal", "-shm"):
            (_env.SCRATCH / f"staging.db{suffix}").unlink(missing_ok=True)
        with db_conn.open_staging() as conn:
            conn.executescript("""
                CREATE TABLE papers (paper_id TEXT PRIMARY KEY, title TEXT, year INTEGER, venue_id TEXT, venue_name TEXT, total_authors INTEGER, paper_score REAL, topics TEXT, doi TEXT);
                CREATE TABLE authors (author_id TEXT PRIMARY KEY, name TEXT, orcid TEXT, canonical_author_id TEXT);
                CREATE TABLE institutions (inst_id TEXT PRIMARY KEY, ror TEXT, openalex_id TEXT, display_name TEXT, location_code TEXT, canonical_inst_id TEXT);
                CREATE TABLE authorships (paper_id TEXT, author_id TEXT, raw_affiliation_string TEXT, openalex_institution_id TEXT, corrected_institution_id TEXT, score_share REAL, UNIQUE(paper_id, author_id, openalex_institution_id));
                CREATE TABLE paper_text (paper_id TEXT PRIMARY KEY, abstract_openalex TEXT);
                INSERT INTO authorships (paper_id, author_id, openalex_institution_id) VALUES ('W1', 'A1', NULL);
                INSERT INTO authorships (paper_id, author_id, openalex_institution_id) VALUES ('W1', 'A1', NULL);
            """)
        db_conn.init_db()
        with db_conn.open_staging() as conn:
            count = conn.execute("SELECT COUNT(*) FROM authorships WHERE paper_id='W1' AND author_id='A1'").fetchone()[0]
            self.assertEqual(count, 1)
            with self.assertRaises(db_conn.sqlite3.IntegrityError):
                conn.execute("INSERT INTO authorships (paper_id, author_id, openalex_institution_id) VALUES ('W1', 'A1', NULL)")

    def test_init_db_upgrades_legacy_staging_and_drops_legacy_index(self):
        for suffix in ("", "-wal", "-shm"):
            (_env.SCRATCH / f"staging.db{suffix}").unlink(missing_ok=True)
        # Simulate a legacy staging database missing new columns and holding rejected_merges.
        with db_conn.open_staging() as conn:
            conn.executescript("""
                CREATE TABLE papers (paper_id TEXT PRIMARY KEY, title TEXT, year INTEGER, venue_id TEXT, venue_name TEXT, total_authors INTEGER, paper_score REAL, topics TEXT, doi TEXT);
                CREATE TABLE authors (author_id TEXT PRIMARY KEY, name TEXT, orcid TEXT, canonical_author_id TEXT);
                CREATE TABLE institutions (inst_id TEXT PRIMARY KEY, ror TEXT, openalex_id TEXT, display_name TEXT, location_code TEXT, canonical_inst_id TEXT);
                CREATE TABLE authorships (paper_id TEXT, author_id TEXT, raw_affiliation_string TEXT, openalex_institution_id TEXT, corrected_institution_id TEXT, score_share REAL);
                CREATE TABLE paper_text (paper_id TEXT PRIMARY KEY, abstract_openalex TEXT);
                CREATE TABLE rejected_merges (entity_type TEXT, id_1 TEXT, id_2 TEXT);
                CREATE INDEX idx_authorships_raw_affil ON authorships(raw_affiliation_string);
            """)
        db_conn.init_db()
        # Idempotent second run must succeed cleanly as well.
        db_conn.init_db()
        with db_conn.open_staging() as conn:
            paper_cols = {r[1] for r in conn.execute("PRAGMA table_info(papers)")}
            auth_cols = {r[1] for r in conn.execute("PRAGMA table_info(authorships)")}
            text_cols = {r[1] for r in conn.execute("PRAGMA table_info(paper_text)")}
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            indexes = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")}
        self.assertNotIn("idx_authorships_raw_affil", indexes)
        self.assertNotIn("rejected_merges", tables)
        self.assertTrue({"publication_date", "first_page", "last_page", "pmid", "pmcid"}.issubset(paper_cols))
        self.assertTrue({"author_order", "openalex_location_codes", "clean_affiliation_rors"}.issubset(auth_cols))
        self.assertTrue({"grants", "is_erratum_crossref"}.issubset(text_cols))

    def test_init_cache_db_creates_ttl_tables_and_migrates_legacy_tables(self):
        _env.fresh_cache()
        db_conn.close_all_cache_connections()
        for suffix in ("", "-wal", "-shm"):
            (_env.SCRATCH / f"api_cache.db{suffix}").unlink(missing_ok=True)
        # Simulate a legacy api_cache.db created without fetched_at.
        with db_conn.open_cache() as conn:
            conn.execute("CREATE TABLE api_cache (url TEXT PRIMARY KEY, response TEXT)")
            conn.execute("CREATE TABLE ror_api_cache (url TEXT PRIMARY KEY, response TEXT)")
        db_conn.init_cache_db()
        with db_conn.open_cache() as conn:
            api_cols = {r[1] for r in conn.execute("PRAGMA table_info(api_cache)")}
            ror_cols = {r[1] for r in conn.execute("PRAGMA table_info(ror_api_cache)")}
        self.assertIn("fetched_at", api_cols)
        self.assertIn("fetched_at", ror_cols)

    def test_reference_db_holds_the_offline_tables(self):
        _env.fresh_cache()
        with db_conn.open_reference() as conn:
            tables = db_conn.reference_tables(conn)
            indexes = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")}
            ror_domains_sql = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='ror_domains'").fetchone()[0]
        for tbl in ("ror_organizations", "ror_domains", "retraction_watch", "retraction_watch_meta", "arxiv_records",
                    "arxiv_dump_meta"):
            self.assertIn(tbl, tables)
        self.assertIn("WITHOUT ROWID", ror_domains_sql.upper())
        self.assertIn("idx_arxiv_records_doi", indexes)
        self.assertIn("idx_arxiv_records_norm_title", indexes)
        with db_conn.open_cache() as conn:
            cache_tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertFalse(cache_tables & {"ror_organizations", "retraction_watch", "arxiv_records"})

    def test_reference_tables_an_older_api_cache_holds_move_into_reference_db(self):
        _env.fresh_cache()
        db_conn.close_all_cache_connections()
        for suffix in ("", "-wal", "-shm"):
            (_env.SCRATCH / f"reference.db{suffix}").unlink(missing_ok=True)
        with db_conn.open_cache() as conn:
            conn.executescript("""
                CREATE TABLE retraction_watch (doi TEXT PRIMARY KEY, nature TEXT NOT NULL, reason TEXT, retraction_date TEXT);
                INSERT INTO retraction_watch VALUES ('10.1/old', 'Retraction', NULL, NULL);
                CREATE TABLE arxiv_records (arxiv_id TEXT PRIMARY KEY, doi TEXT, norm_title TEXT, title TEXT, abstract TEXT,
                                            primary_cat TEXT, categories TEXT, authors TEXT, updated TEXT);
                INSERT INTO arxiv_records VALUES ('2401.00001', NULL, 't', 'T', 'A', 'quant-ph', '[]', '[]', NULL);
            """)
        db_conn.close_all_cache_connections()
        from pipeline.clients import arxiv_oai_client, retraction_watch_client
        self.assertEqual(set(retraction_watch_client.lookup_retractions(["10.1/old"])), {"10.1/old"})
        self.assertIn("2401.00001", arxiv_oai_client.lookup_by_ids(["2401.00001"]))
        with db_conn.open_cache() as conn:
            cache_tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertNotIn("retraction_watch", cache_tables)
        self.assertNotIn("arxiv_records", cache_tables)


class SharedTextUtilitiesTests(unittest.TestCase):
    def test_clean_abstract_strips_leading_label_and_boilerplate(self):
        raw = (
            "<jats:p>Abstract: We show H&lt;sub&gt;2&lt;/sub&gt;O states. "
            "Physics Subject Headings (PhySH) Quantum computation</jats:p>"
        )
        self.assertEqual(text_utils.clean_abstract(raw), "We show H 2 O states.")

    def test_clean_title_decodes_html_bracket_scripts_tex_accents_and_simple_dollars(self):
        self.assertEqual(
            text_utils.clean_title("Gapped spin liquid with Z[subscript 2] topological order"),
            "Gapped spin liquid with Z2 topological order",
        )
        self.assertEqual(
            text_utils.clean_title(r"Quantum R\'enyi divergences and Schr\"odinger cats"),
            "Quantum Rényi divergences and Schrödinger cats",
        )
        self.assertEqual(
            text_utils.clean_title("Measurements of $Z$-boson &amp; H<sub>2</sub>O in Shor&amp;apos;s algorithm"),
            "Measurements of Z-boson & H2O in Shor's algorithm",
        )
        # Clean Nature/APS display & inline TeX math wrappers while preserving currency and complex equations.
        self.assertEqual(
            text_utils.clean_title(r"Test via $$\Lambda \bar{\Lambda }$$ system"),
            "Test via Λ Λ̄ system",
        )
        self.assertEqual(
            text_utils.clean_title(r"Simple analytical flux-tuned $\small{iSWAP}$ pulses for leakage suppression"),
            "Simple analytical flux-tuned iSWAP pulses for leakage suppression",
        )
        self.assertEqual(
            text_utils.clean_title(r"Clique Homology is $${{\mathsf{QMA}}}_{1}$$-hard"),
            "Clique Homology is QMA1-hard",
        )
        self.assertEqual(
            text_utils.clean_title(r"SL$$(2,{\mathbb{C}})$$ non-Abelian gauge fields"),
            "SL(2,C) non-Abelian gauge fields",
        )
        self.assertEqual(
            text_utils.clean_title(r"Unbroken $${{{\mathscr{P}}}}{{{\mathscr{T}}}}$$-symmetry"),
            "Unbroken PT-symmetry",
        )
        self.assertEqual(
            text_utils.clean_title(r"Breaking tradeoff in $${\mathscr{ \mathcal P \mathcal T }}$$-symmetric systems"),
            "Breaking tradeoff in PT-symmetric systems",
        )
        self.assertEqual(
            text_utils.clean_title(r"Interference in a $${\pmb{\mathbb{Z}}}_{\bf{2}}$$ lattice gauge theory"),
            "Interference in a Z2 lattice gauge theory",
        )
        self.assertEqual(
            text_utils.clean_title(r"States in Dimensions $${d \leqslant 3}$$ and $${\varvec{\nu }}$$ = 1/3"),
            "States in Dimensions d ≤ 3 and ν = 1/3",
        )
        self.assertEqual(
            text_utils.clean_title(r"$$\hbox {W}^*$$-Superrigidity for spin-$$\frac{1}{2}$$ and $t-t^\prime$ chains"),
            "W*-Superrigidity for spin-1/2 and t-t′ chains",
        )
        self.assertEqual(
            text_utils.clean_title("Test quantum mechanics in space — invest US$1 billion"),
            "Test quantum mechanics in space — invest US$1 billion",
        )
        # Complex LaTeX equations with unknown commands stay intact rather than being altered.
        self.assertEqual(
            text_utils.clean_title(r"Solving $\frac{\partial \psi}{\partial t} = H\psi$ numerically"),
            r"Solving $\frac{\partial \psi}{\partial t} = H\psi$ numerically",
        )

    def test_clean_abstract_strips_revised_footers_authors_copyright_pacs_and_latex(self):
        rev_raw = (
            "We measure entanglement entropy. 1 More Received 25 July 2018 Revised 10 February 2019 "
            "Accepted 1 March 2019 DOI: https://doi.org/10.1103/PhysRevLett.122.123401 © 2019 American Physical Society"
        )
        self.assertEqual(text_utils.clean_abstract(rev_raw), "We measure entanglement entropy.")

        authors_copy = (
            "Control of nonequilibrium dynamics. © 2020 authors. Published by the American Physical Society."
        )
        self.assertEqual(text_utils.clean_abstract(authors_copy), "Control of nonequilibrium dynamics.")

        pacs_raw = "We calculate crystal momentum distributions. PACS numbers: 67.85.-d,67.85.Hj,67.85.Fg."
        self.assertEqual(text_utils.clean_abstract(pacs_raw), "We calculate crystal momentum distributions.")

        kw_raw = "We characterize neutral atoms. (Keywords: Rydberg atoms, quantum simulation)"
        self.assertEqual(text_utils.clean_abstract(kw_raw), "We characterize neutral atoms.")

        latex_raw = (
            r"We map $\ensuremath{\rho}$ to $\ensuremath{\sigma}$ on $\mathrm{Sn}\text{\ensuremath{-}}V$ "
            r"centers for $t\ensuremath{\ge}3$ at $128\ifmmode\times\else\texttimes\fi128$ and $1\text{-}\textmu{}\text{s}$ "
            r"in ``catalog of knowledge''."
        )
        self.assertEqual(
            text_utils.clean_abstract(latex_raw),
            'We map ρ to σ on Sn-V centers for t≥3 at 128×128 and 1-μs in "catalog of knowledge".',
        )

    def test_best_abstract_rescues_aps_popular_summary_and_rejects_placeholders(self):
        pop_summary = (
            "Researchers show how a superconducting processor can detect logical errors in real time, "
            "bringing fault-tolerant quantum computing closer to practical reality."
        )
        full_arxiv = (
            "We experimentally demonstrate real-time quantum error detection and decoding on a "
            "distance-five superconducting surface code architecture. By integrating low-latency "
            "cryogenic readout electronics with a streaming minimum-weight perfect-matching decoder, "
            "we achieve sub-microsecond syndrome processing per cycle across fifty error-correction rounds. "
            "Logical error rates scale exponentially with code distance under realistic circuit-level noise, "
            "confirming scalable suppression of bit-flip and phase-flip errors across all measured logical bases."
        )
        self.assertEqual(text_utils.best_abstract(pop_summary, full_arxiv), full_arxiv)
        # Without a fuller arXiv/Crossref abstract, a short news teaser is preserved (for classify_articles).
        self.assertEqual(text_utils.best_abstract(pop_summary, None), pop_summary)
        # Accepted-manuscript placeholder stubs are rejected in favor of real abstracts (or empty string).
        stub = (
            "This article has been accepted for publication in Physical Review Letters. "
            "Published by American Physical Society. All rights reserved."
        )
        self.assertEqual(text_utils.best_abstract(stub, full_arxiv), full_arxiv)
        self.assertEqual(text_utils.best_abstract(stub, None), "")

    def test_homoglyph_repair_display_name_markup_and_extract_latin_name(self):
        # Mixed Cyrillic/Greek lookalikes in Latin names are repaired rather than stripped.
        self.assertEqual(text_utils.extract_latin_name("Аnton I. Ivanov"), "Anton I. Ivanov")
        self.assertEqual(text_utils.extract_latin_name("Мarco Rossi"), "Marco Rossi")
        self.assertEqual(text_utils.extract_latin_name("Η. Weber"), "H. Weber")
        self.assertEqual(text_utils.extract_latin_name("А. А. Smirnov"), "A. A. Smirnov")
        self.assertEqual(text_utils.extract_latin_name("F. Κ. Kostas"), "F. K. Kostas")
        # True non-Latin glosses paired with Latin names still strip cleanly.
        self.assertEqual(text_utils.extract_latin_name("李明 Li Ming"), "Li Ming")
        self.assertEqual(text_utils.extract_latin_name("А. Б. Петров A. B. Petrov"), "A. B. Petrov")
        # Pure Cyrillic or pure Latin return None.
        self.assertIsNone(text_utils.extract_latin_name("И. П. Иванов"))
        self.assertIsNone(text_utils.extract_latin_name("John Smith"))

        # BibTeX braces, TeX accents, leading/doubled combining marks, and homoglyphs in display names.
        self.assertEqual(text_utils.format_display_name("Fr{é}d{é}ric Moreau"), "Frédéric Moreau")
        self.assertEqual(
            text_utils.format_display_name("Henrik Testberg Sk{ae}r Examplesen"),
            "Henrik Testberg Skaer Examplesen",
        )
        self.assertEqual(text_utils.format_display_name("\u0301Angel Morales"), "Ángel Morales")
        self.assertEqual(text_utils.format_display_name("Irena G. Nová\u0308"), "Irena G. Nová")
        self.assertEqual(text_utils.format_display_name("Marko Petrović\u0301"), "Marko Petrović")
        self.assertEqual(text_utils.format_display_name("Η. Weber"), "H. Weber")
        self.assertEqual(text_utils.format_display_name("Аnton I. Ivanov"), "Anton I. Ivanov")
        # Valid multi-diacritic Vietnamese & pure Cyrillic stay intact.
        self.assertEqual(text_utils.format_display_name("Trần Quốc Bảo"), "Trần Quốc Bảo")
        self.assertEqual(text_utils.format_display_name("И. П. Иванов"), "И. П. Иванов")

    def test_format_display_name_handles_html_spaces_commas_and_casing(self):
        self.assertEqual(text_utils.format_display_name("Marco Dall&apos;Orto"), "Marco Dall'Orto")
        self.assertEqual(text_utils.format_display_name("Lucas  Martin Weber"), "Lucas Martin Weber")
        self.assertEqual(text_utils.format_display_name("Kowalska-Płońska, Anna"), "Anna Kowalska-Płońska")
        self.assertEqual(text_utils.format_display_name("Carter, Robert Dean, Jr."), "Robert Dean Carter Jr.")
        self.assertEqual(text_utils.format_display_name("John Smith, Jr."), "John Smith Jr.")
        self.assertEqual(text_utils.format_display_name("MARCO ROSSI"), "Marco Rossi")
        self.assertEqual(text_utils.format_display_name("LIN WEI-MING"), "Lin Wei-Ming")
        self.assertEqual(text_utils.format_display_name("EDWARD A. CARTER"), "Edward A. Carter")
        self.assertEqual(text_utils.format_display_name("JAN VAN DER BERG"), "Jan van der Berg")
        self.assertEqual(text_utils.format_display_name("nadia karpov"), "Nadia Karpov")
        self.assertEqual(text_utils.format_display_name("JOHN DOE III"), "John Doe III")
        # Preserve valid mixed case, pure initials, non-Latin, and placeholders.
        self.assertEqual(text_utils.format_display_name("Jan van Dijk"), "Jan van Dijk")
        self.assertEqual(text_utils.format_display_name("Y. W."), "Y. W.")
        self.assertEqual(text_utils.format_display_name("И. П. Иванов"), "И. П. Иванов")
        self.assertEqual(text_utils.format_display_name("Anonymous"), "Anonymous")

    def test_clean_paper_text_formats_abstract_and_keyword_fallback(self):
        self.assertEqual(
            text_utils.clean_paper_text(
                "H<sub>2</sub>O $Z$-states",
                ab_oa="Abstract: Clean body. © 2024 American Physical Society",
                document_prefix="passage: ",
            ),
            "passage: H2O Z-states. Clean body.",
        )
        self.assertEqual(
            text_utils.clean_paper_text(
                "No Abstract Paper",
                keywords=[["Surface Code", 0.9], ["QEC", 0.8]],
            ),
            "No Abstract Paper. Keywords: Surface Code; QEC.",
        )


class IdentifiersTests(unittest.TestCase):
    def test_doi_and_repository_prefix_normalization(self):
        self.assertEqual(id_utils.normalize_doi("https://dx.doi.org/10.1103/PRXQuantum.5.010301."), "10.1103/prxquantum.5.010301")
        self.assertEqual(id_utils.normalize_doi("doi:10.5281/zenodo.12345"), "10.5281/zenodo.12345")
        self.assertIsNone(id_utils.normalize_doi_or_none("   "))
        self.assertTrue(id_utils.is_repository_doi("10.17632/abc"))
        self.assertTrue(id_utils.is_repository_doi("10.7910/DVN/123"))
        self.assertFalse(id_utils.is_repository_doi("10.1103/PhysRevLett.130.010501"))

    def test_orcid_normalization_and_iso7064_checksum(self):
        # Valid ORCIDs including check digit 'X' (official ORCID example IDs).
        self.assertTrue(id_utils.is_valid_orcid_checksum("0000-0002-1825-0097"))
        self.assertTrue(id_utils.is_valid_orcid_checksum("0000-0002-1694-233X"))
        self.assertFalse(id_utils.is_valid_orcid_checksum("0000-0002-1825-0098"))
        self.assertEqual(
            id_utils.normalize_orcid("https://orcid.org/0000-0002-1694-233x", validate_checksum=True),
            "0000-0002-1694-233X",
        )
        self.assertIsNone(id_utils.normalize_orcid("0000-0002-1825-0098", validate_checksum=True))
        self.assertEqual(id_utils.normalize_orcid("0000-0002-1825-0098", validate_checksum=False), "0000-0002-1825-0098")

    def test_clean_arxiv_id_handles_new_legacy_urls_dois_and_oai(self):
        self.assertEqual(id_utils.clean_arxiv_id("https://arxiv.org/abs/2301.12345v2"), "2301.12345")
        self.assertEqual(id_utils.clean_arxiv_id("http://arxiv.org/pdf/2301.12345.pdf"), "2301.12345")
        self.assertEqual(id_utils.clean_arxiv_id("10.48550/arXiv.2405.0001v3"), "2405.0001")
        self.assertEqual(id_utils.clean_arxiv_id("arXiv:quant-ph/0501001v1"), "quant-ph/0501001")
        self.assertEqual(id_utils.clean_arxiv_id("oai:arXiv.org:cond-mat.mes-hall/0601234"), "cond-mat.mes-hall/0601234")
        self.assertIsNone(id_utils.clean_arxiv_id("not-an-arxiv-id"))

    def test_is_latin_name_unicode_complete(self):
        self.assertTrue(id_utils.is_latin_name("Alice Smith"))
        self.assertTrue(id_utils.is_latin_name("Łukasz Żółć"))
        self.assertTrue(id_utils.is_latin_name("Ørsted"))
        self.assertFalse(id_utils.is_latin_name("И. П. Иванов"))
        self.assertFalse(id_utils.is_latin_name("Γεώργιος"))
        self.assertFalse(id_utils.is_latin_name("محمد"))
        self.assertFalse(id_utils.is_latin_name("आदित्य"))
        self.assertFalse(id_utils.is_latin_name("李明 Li Ming"))
        self.assertFalse(id_utils.is_latin_name("12345"))


class CacheStoreTtlTests(unittest.TestCase):
    def setUp(self):
        _env.fresh_cache()

    def test_positive_hits_persist_while_null_misses_expire_after_ttl(self):
        t0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
        cache_store.set_cached("https://example.org/ok", {"a": 1}, now=t0)
        cache_store.set_cached("https://example.org/miss", None, now=t0)

        # Within 21 days: both hit (miss returns (True, None)).
        t_fresh = t0 + timedelta(days=10)
        self.assertEqual(cache_store.get_cached("https://example.org/ok", now=t_fresh), (True, {"a": 1}))
        self.assertEqual(cache_store.get_cached("https://example.org/miss", now=t_fresh), (True, None))

        # Past 21 days: positive hit still hits; NULL miss expires and returns (False, None).
        t_stale = t0 + timedelta(days=25)
        self.assertEqual(cache_store.get_cached("https://example.org/ok", now=t_stale), (True, {"a": 1}))
        self.assertEqual(cache_store.get_cached("https://example.org/miss", now=t_stale), (False, None))

        # Explicit ttl_days expires positive hits; bypass=True skips cache unconditionally.
        self.assertEqual(cache_store.get_cached("https://example.org/ok", ttl_days=14, now=t_stale), (False, None))
        self.assertEqual(cache_store.get_cached("https://example.org/ok", bypass=True, now=t_fresh), (False, None))

    def test_legacy_rows_without_fetched_at_remain_readable(self):
        with db_conn.open_cache() as conn:
            conn.execute("INSERT INTO api_cache (url, response) VALUES (?, ?)", ("https://example.org/legacy", '{"x":2}'))
            conn.execute("INSERT INTO api_cache (url, response) VALUES (?, ?)", ("https://example.org/legacy_miss", None))
        self.assertEqual(cache_store.get_cached("https://example.org/legacy"), (True, {"x": 2}))
        self.assertEqual(cache_store.get_cached("https://example.org/legacy_miss"), (True, None))
        self.assertEqual(cache_store.get_cached("https://example.org/legacy_miss", expire_legacy_misses=True), (False, None))

    def test_cache_connection_reuses_handle_and_resets_across_path_switch_and_unlink(self):
        with db_conn.open_cache() as conn1:
            id1 = id(conn1)
        with db_conn.open_cache() as conn2:
            id2 = id(conn2)
        self.assertEqual(id1, id2)

        # Schema-once: repeated get_cached/set_cached calls do not reopen connections.
        cache_store.set_cached("https://example.org/reuse", {"ok": True})
        with mock.patch.object(db_conn, "get_cache_connection", side_effect=AssertionError("should reuse pooled conn")):
            self.assertEqual(cache_store.get_cached("https://example.org/reuse"), (True, {"ok": True}))

        # Nested open_cache blocks share the transaction and roll back cleanly on error.
        with self.assertRaises(RuntimeError):
            with db_conn.open_cache() as outer:
                outer.execute("INSERT OR REPLACE INTO api_cache (url, response) VALUES ('https://example.org/nested', '1')")
                with db_conn.open_cache() as inner:
                    self.assertIs(inner, outer)
                raise RuntimeError("abort outer")
        self.assertEqual(cache_store.get_cached("https://example.org/nested"), (False, None))

        # Switching CACHE_DB_PATH opens a fresh connection isolated from the primary cache DB.
        orig_path = db_conn.CACHE_DB_PATH
        with tempfile.TemporaryDirectory() as td:
            alt_db = str(Path(td) / "alt_cache.db")
            try:
                db_conn.CACHE_DB_PATH = alt_db
                self.assertEqual(cache_store.get_cached("https://example.org/reuse"), (False, None))
                cache_store.set_cached("https://example.org/alt", {"alt": 1})
                self.assertEqual(cache_store.get_cached("https://example.org/alt"), (True, {"alt": 1}))
            finally:
                db_conn.CACHE_DB_PATH = orig_path
                db_conn.close_cache_connection()

        # Primary cache still holds its original row; unlinking resets cleanly to a fresh DB.
        self.assertEqual(cache_store.get_cached("https://example.org/reuse"), (True, {"ok": True}))
        for suffix in ("", "-wal", "-shm"):
            (_env.SCRATCH / f"api_cache.db{suffix}").unlink(missing_ok=True)
        self.assertEqual(cache_store.get_cached("https://example.org/reuse"), (False, None))

    def test_prune_cache_removes_superseded_ror_profiles_and_expired_misses_and_vacuums(self):
        t0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
        t_now = t0 + timedelta(days=30)
        t_fresh = t_now - timedelta(days=5)

        # Positive hit, fresh miss, expired miss, and legacy (no fetched_at) miss in api_cache.
        cache_store.set_cached("https://example.org/hit", {"ok": True}, now=t0)
        cache_store.set_cached("https://example.org/miss-fresh", None, now=t_fresh)
        cache_store.set_cached("https://example.org/miss-expired", None, now=t0)
        with db_conn.open_cache() as conn:
            conn.execute("INSERT INTO api_cache (url, response, fetched_at) VALUES (?, NULL, NULL)",
                         ("https://example.org/miss-legacy",))

        # ROR API cache entries: v1/v2 profiles for 05a28rw58 (will be in dump), profile for unknown ID,
        # positive affiliation search hit, and expired affiliation search miss.
        big_payload = {"id": "https://ror.org/05a28rw58", "pad": "x" * 20000}
        cache_store.set_cached("https://api.ror.org/organizations/05a28rw58", big_payload, table="ror_api_cache", now=t0)
        cache_store.set_cached("https://api.ror.org/v2/organizations/05a28rw58", big_payload, table="ror_api_cache", now=t0)
        cache_store.set_cached("https://api.ror.org/organizations/09notindump", {"id": "https://ror.org/09notindump"}, table="ror_api_cache", now=t0)
        cache_store.set_cached("https://api.ror.org/organizations?affiliation=ETH%20Zurich", {"items": []}, table="ror_api_cache", now=t0)
        cache_store.set_cached("https://api.ror.org/organizations?affiliation=Missing", None, table="ror_api_cache", now=t0)

        # Without ror_organizations populated, direct ROR profile rows must not be dropped.
        dry_no_dump = cache_store.prune_cache(dry_run=True, now=t_now)
        self.assertEqual(dry_no_dump["superseded_ror_profiles"], 0)
        self.assertEqual(dry_no_dump["expired_api_misses"], 1)
        self.assertEqual(dry_no_dump["expired_ror_misses"], 1)

        # Index ROR dump containing 05a28rw58 -> both v1 & v2 profile URLs become superseded.
        ror_client.load_ror_dump_records(_sample_ror_records(), source="test")

        # Dry run reports exact counts without deleting anything.
        dry = cache_store.prune_cache(dry_run=True, now=t_now)
        self.assertEqual(dry["superseded_ror_profiles"], 2)
        self.assertEqual(dry["expired_api_misses"], 1)
        self.assertEqual(dry["expired_ror_misses"], 1)

        # Real prune deletes superseded profiles + expired misses, preserves fresh/legacy/affiliation/unknown rows,
        # refreshes sqlite_stat1 via ANALYZE, and compacts via VACUUM.
        stats = cache_store.prune_cache(now=t_now)
        self.assertEqual(stats["superseded_ror_profiles"], 2)
        self.assertEqual(stats["expired_api_misses"], 1)
        self.assertEqual(stats["expired_ror_misses"], 1)
        self.assertLessEqual(stats["bytes_after"], stats["bytes_before"])

        with db_conn.open_cache() as conn:
            api_urls = {r[0] for r in conn.execute("SELECT url FROM api_cache")}
            ror_urls = {r[0] for r in conn.execute("SELECT url FROM ror_api_cache")}
            stat_rows = conn.execute("SELECT COUNT(*) FROM sqlite_stat1").fetchone()[0]
        self.assertEqual(api_urls, {
            "https://example.org/hit",
            "https://example.org/miss-fresh",
            "https://example.org/miss-legacy",
        })
        self.assertEqual(ror_urls, {
            "https://api.ror.org/organizations/09notindump",
            "https://api.ror.org/organizations?affiliation=ETH%20Zurich",
        })
        self.assertGreater(stat_rows, 0)

        # Explicit drop_legacy_misses removes pre-TTL NULL rows.
        stats2 = cache_store.prune_cache(drop_legacy_misses=True, now=t_now)
        self.assertEqual(stats2["expired_api_misses"], 1)
        with db_conn.open_cache() as conn:
            self.assertNotIn("https://example.org/miss-legacy", {r[0] for r in conn.execute("SELECT url FROM api_cache")})

        # Missing api_cache.db is a safe no-op and does not create an empty file.
        db_conn.close_cache_connection()
        for suffix in ("", "-wal", "-shm"):
            (_env.SCRATCH / f"api_cache.db{suffix}").unlink(missing_ok=True)
        empty_stats = cache_store.prune_cache(now=t_now)
        self.assertEqual(empty_stats["bytes_before"], 0)
        self.assertFalse((_env.SCRATCH / "api_cache.db").exists())

    def test_prune_cache_dry_run_does_not_create_reference_db_or_migrate_legacy_tables(self):
        db_conn.close_all_cache_connections()
        for name in ("api_cache.db", "reference.db"):
            for suffix in ("", "-wal", "-shm"):
                (_env.SCRATCH / f"{name}{suffix}").unlink(missing_ok=True)
        cache_store.set_cached("https://api.ror.org/organizations/05a28rw58", {"id": "https://ror.org/05a28rw58"}, table="ror_api_cache")
        with db_conn.open_cache() as conn:
            conn.execute("CREATE TABLE ror_organizations (ror_id TEXT PRIMARY KEY, status TEXT, location_code TEXT, lat REAL, lng REAL, city TEXT, display_name TEXT, record TEXT NOT NULL)")
            conn.execute("INSERT INTO ror_organizations VALUES ('05a28rw58', 'active', 'CH', NULL, NULL, NULL, 'ETH Zurich', '{}')")

        dry = cache_store.prune_cache(dry_run=True)
        self.assertEqual(dry["superseded_ror_profiles"], 1)
        self.assertFalse((_env.SCRATCH / "reference.db").exists())
        with db_conn.open_cache() as conn:
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
            self.assertIn("ror_organizations", tables)


class ScopeDoiPrefixTests(unittest.TestCase):
    def test_production_scope_has_valid_doi_prefixes_and_two_tier_venue_policy(self):
        from pipeline.core.scope import parse_topic_filter

        prod_scope = load_scope(_env.ROOT / "pipeline" / "config" / "scope.json")
        self.assertEqual(len(prod_scope.venues), 42)
        dedicated_qist = {
            "PRX Quantum",
            "npj Quantum Information",
            "Quantum",
            "Quantum Science and Technology",
            "Optica Quantum",
            "APL Quantum",
            "IEEE Transactions on Quantum Engineering",
            "ACM Transactions on Quantum Computing",
        }
        multi_publisher_venues = {"ISCA", "MICRO"}
        self.assertEqual(prod_scope.core_topic_ids, ("T10020", "T10682"))
        self.assertEqual(
            prod_scope.primary_topic_ids,
            ("T10022", "T10425", "T10622", "T11414", "T11804", "T12612"),
        )
        expected_general_filter = (
            "any:T10020|T10682;primary:T10022|T10425|T10622|T11414|T11804|T12612"
        )
        self.assertEqual(
            parse_topic_filter(expected_general_filter),
            [
                ("topics.id", "T10020|T10682"),
                ("primary_topic.id", "T10022|T10425|T10622|T11414|T11804|T12612"),
            ],
        )
        for v in prod_scope.venues:
            if v.name in dedicated_qist:
                self.assertFalse(v.requires_topic_filter, f"Dedicated QIST venue {v.name} should not require OpenAlex topic filter")
                self.assertEqual(prod_scope.topic_filter(v), "")
                self.assertEqual(prod_scope.topic_filter_queries(v), [])
            else:
                self.assertTrue(v.requires_topic_filter, f"Broad venue {v.name} should keep requires_topic_filter=True")
                self.assertEqual(prod_scope.topic_filter(v), expected_general_filter)
                self.assertEqual(
                    prod_scope.topic_filter_queries(v),
                    [
                        ("topics.id", "T10020|T10682"),
                        ("primary_topic.id", "T10022|T10425|T10622|T11414|T11804|T12612"),
                    ],
                )
            if v.name in multi_publisher_venues:
                self.assertIsNone(v.doi_prefix, f"Multi-publisher conference {v.name} should omit single doi_prefix")
            else:
                self.assertIsNotNone(v.doi_prefix, f"{v.name} missing doi_prefix")
        self.assertEqual(prod_scope.venue_doi_prefix("S4210195673"), "10.1103")
        self.assertEqual(prod_scope.venue_doi_prefix("S137773608"), "10.1038")
        self.assertEqual(prod_scope.venue_doi_prefix("S3880285"), "10.1126")
        self.assertEqual(prod_scope.venue_doi_prefix("S4210226432"), "10.22331")
        self.assertEqual(prod_scope.venue_doi_prefix("S4210177720"), "10.1088")
        self.assertEqual(prod_scope.venue_doi_prefix("S4210240247"), "10.1103")
        self.assertEqual(prod_scope.venue_doi_prefix("S4502562"), "10.1109")
        self.assertEqual(prod_scope.venue_doi_prefix("S7407087723"), "10.1145")
        self.assertIsNone(prod_scope.venue_doi_prefix("S4393916863"))
        self.assertIsNone(prod_scope.venue_doi_prefix("S4210171338"))

    def test_two_precision_corpus_topics_validation_catalogs_and_removed_topic_filter_ids(self):
        from pipeline.core.scope import corpus_catalog, parse_topic_filter, venues_catalog

        base_topics = [
            {"openalex_id": "T10020", "name": "Quantum Information and Cryptography", "match": "any"},
            {"openalex_id": "T10682", "name": "Quantum Computing Algorithms and Architecture"},
            {"openalex_id": "T11804", "name": "Quantum Many-Body Systems", "match": "primary"},
        ]
        with tempfile.TemporaryDirectory() as td:
            ok_path = Path(td) / "ok.json"
            ok_path.write_text(json.dumps({
                "years": {"start": 2024, "end": 2024},
                "corpus_topics": base_topics,
                "venues": [
                    {"openalex_id": "S4210195673", "name": "PRX Quantum", "requires_topic_filter": False},
                    {"openalex_id": "S24807848", "name": "Physical Review Letters", "requires_topic_filter": True},
                    {"openalex_id": "S4210237713", "name": "Physical Review B", "requires_topic_filter": True},
                ],
            }), encoding="utf-8")
            sc = load_scope(ok_path)
            self.assertEqual(sc.topic_filter(sc.venues[0]), "")
            self.assertEqual(sc.topic_filter(sc.venues[1]), "any:T10020|T10682;primary:T11804")
            self.assertEqual(sc.topic_filter(sc.venues[2]), "any:T10020|T10682;primary:T11804")
            self.assertEqual(
                parse_topic_filter(sc.topic_filter(sc.venues[1])),
                [("topics.id", "T10020|T10682"), ("primary_topic.id", "T11804")],
            )
            self.assertEqual(parse_topic_filter("T10020|T10682"), [("topics.id", "T10020|T10682")])
            self.assertEqual(sc.dedicated_venue_ids, frozenset({"S4210195673"}))
            vc = venues_catalog(sc)
            for entry in vc:
                self.assertNotIn("topic_filter_ids", entry)
            cc = corpus_catalog(sc)
            self.assertEqual(
                [t["match"] for t in cc["corpus_topics"]],
                ["any", "any", "primary"],
            )

            # Removed per-venue topic_filter_ids and invalid topic match values must raise ValueError.
            bad_payloads = [
                {
                    "years": {"start": 2024, "end": 2024},
                    "corpus_topics": base_topics,
                    "venues": [{
                        "openalex_id": "S4210237713",
                        "name": "Physical Review B",
                        "requires_topic_filter": True,
                        "topic_filter_ids": ["T10020"],
                    }],
                },
                {
                    "years": {"start": 2024, "end": 2024},
                    "corpus_topics": [{"openalex_id": "T10020", "name": "QIST", "match": "secondary"}],
                    "venues": [{"openalex_id": "S24807848", "name": "PRL", "requires_topic_filter": True}],
                },
            ]
            for i, payload in enumerate(bad_payloads):
                bad_path = Path(td) / f"bad_{i}.json"
                bad_path.write_text(json.dumps(payload), encoding="utf-8")
                with self.assertRaises(ValueError, msg=f"case {i} should fail"):
                    load_scope(bad_path)

    def test_hand_inputs_validates_scope_overrides_and_answer_key_in_scope(self):
        from pipeline.core import hand_inputs

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            bad_scope_ov = td_path / "scope_overrides.json"
            bad_scope_ov.write_text(json.dumps({"papers": {"W1": {"in_scope": "yes"}}}), encoding="utf-8")
            bad_key = td_path / "answer_key.json"
            bad_key.write_text(json.dumps({"papers": [{"paper_id": "W1", "in_scope": "maybe", "labels": []}]}), encoding="utf-8")
            with mock.patch.object(hand_inputs, "SCOPE_OVERRIDES", bad_scope_ov), \
                 mock.patch.object(hand_inputs, "ANSWER_KEY", bad_key):
                probs = hand_inputs.problems()
            self.assertTrue(any("scope_overrides.json" in p for p in probs), probs)
            self.assertTrue(any("non-boolean in_scope" in p for p in probs), probs)

            ok_scope_ov = td_path / "scope_overrides_ok.json"
            ok_scope_ov.write_text(json.dumps({"papers": {"W_MISSING": {"in_scope": False, "reason": "test"}}}), encoding="utf-8")
            _env.fresh_staging()
            with mock.patch.object(hand_inputs, "SCOPE_OVERRIDES", ok_scope_ov), \
                 mock.patch.object(hand_inputs, "ANSWER_KEY", td_path / "no_key.json"), \
                 mock.patch.object(hand_inputs, "OVERRIDES", td_path / "no_ov.json"), \
                 mock.patch.object(hand_inputs, "MERGES", td_path / "no_m.json"):
                with db_conn.open_staging() as conn:
                    notes = hand_inputs.unmatched(conn)
            self.assertTrue(any("Scope overrides: 1 of 1 match nothing" in n for n in notes), notes)

    def test_invalid_doi_prefix_raises_and_omitted_prefix_defaults_to_none(self):
        with tempfile.TemporaryDirectory() as td:
            ok_path = Path(td) / "ok.json"
            ok_path.write_text(json.dumps({
                "years": {"start": 2024, "end": 2024},
                "corpus_topics": [{"openalex_id": "T10020", "name": "QIST"}],
                "venues": [{"openalex_id": "S4210195673", "name": "PRX Quantum", "requires_topic_filter": True}],
            }), encoding="utf-8")
            self.assertIsNone(load_scope(ok_path).venue_doi_prefix("S4210195673"))

            bad_path = Path(td) / "bad.json"
            bad_path.write_text(json.dumps({
                "years": {"start": 2024, "end": 2024},
                "corpus_topics": [{"openalex_id": "T10020", "name": "QIST"}],
                "venues": [{
                    "openalex_id": "S4210195673",
                    "name": "PRX Quantum",
                    "requires_topic_filter": True,
                    "doi_prefix": "https://doi.org/10.1103",
                }],
            }), encoding="utf-8")
            with self.assertRaises(ValueError):
                load_scope(bad_path)


class RorBulkDumpTests(unittest.TestCase):
    def setUp(self):
        _env.fresh_cache()

    def test_import_from_zip_prefers_schema_v2_and_serves_profiles_offline(self):
        records = _sample_ror_records()
        with tempfile.TemporaryDirectory() as td:
            zpath = Path(td) / "v1.50-2026-ror-data.zip"
            with zipfile.ZipFile(zpath, "w") as zf:
                zf.writestr("v1.50-ror-data.json", json.dumps([]))
                zf.writestr("v1.50-ror-data_schema_v2.json", json.dumps(records))
            count = ror_client.import_ror_dump_file(zpath)

        self.assertEqual(count, 2)
        self.assertTrue(ror_client.has_ror_dump())
        self.assertEqual(ror_client.ror_dump_info()["count"], "2")

        with mock.patch.object(ror_client, "fetch_ror_api") as mocked_http:
            eth = ror_client.get_ror_profile("https://ror.org/05a28rw58")
            mocked_http.assert_not_called()
        self.assertIsNotNone(eth)
        self.assertEqual(ror_client.extract_ror_location(eth), "CH")
        self.assertEqual(ror_client.extract_ror_display_name(eth), "ETH Zurich")
        self.assertEqual(eth.get("domains"), ["ethz.ch"])
        self.assertEqual(len(eth.get("links") or []), 2)
        self.assertNotIn("extra_unused_blob", eth)

        # Missing ID still falls back to fetch_ror_api using ROR v2 endpoint.
        with mock.patch.object(ror_client, "fetch_ror_api", return_value={"id": "https://ror.org/09missing"}) as mocked_http:
            got = ror_client.get_ror_profile("09missing")
            mocked_http.assert_called_once_with("https://api.ror.org/v2/organizations/09missing")
            self.assertEqual(got["id"], "https://ror.org/09missing")

    def test_lookup_by_name_handles_non_nfkd_latin_and_acronyms_flag(self):
        ror_client.load_ror_dump_records(_sample_ror_records(), source="unit-test", version="v2")
        self.assertEqual(len(ror_client.lookup_ror_by_name("Orsted Lab Lodz")), 1)
        self.assertEqual(ror_client.lookup_ror_by_name("ETHZ", include_acronyms=False), [])
        self.assertEqual(len(ror_client.lookup_ror_by_name("ETHZ", include_acronyms=True)), 1)

    def test_lookup_by_domain_matches_exact_subdomains_and_blocks_generic_domains(self):
        ror_client.load_ror_dump_records(_sample_ror_records(), source="unit-test", version="v2")
        # Direct domain, www-prefixed URL, and institutional email subdomain walk-up.
        self.assertEqual([r["id"] for r in ror_client.lookup_ror_by_domain("ethz.ch")], ["https://ror.org/05a28rw58"])
        self.assertEqual([r["id"] for r in ror_client.lookup_ror_by_domain("https://www.ethz.ch/en")], ["https://ror.org/05a28rw58"])
        self.assertEqual([r["id"] for r in ror_client.lookup_ror_by_domain("alice@phys.ethz.ch")], ["https://ror.org/05a28rw58"])
        self.assertEqual(
            [r["id"] for r in ror_client.lookup_ror_by_domain("bob@qutech.orsted-lodz.edu.pl")],
            ["https://ror.org/01fake002"],
        )
        # Wikipedia links, generic webmail (even if present in raw data), and bare public suffixes are excluded.
        self.assertEqual(ror_client.lookup_ror_by_domain("en.wikipedia.org"), [])
        self.assertEqual(ror_client.lookup_ror_by_domain("alice@gmail.com"), [])
        self.assertEqual(ror_client.lookup_ror_by_domain("bob@qq.com"), [])
        self.assertEqual(ror_client.lookup_ror_by_domain("edu.pl"), [])
        self.assertEqual(ror_client.lookup_ror_by_domain("unknown.ac.uk"), [])

    def test_load_local_ror_profiles_merges_dump_and_v1_v2_api_cache(self):
        with db_conn.open_cache() as conn:
            conn.execute(
                "INSERT INTO ror_api_cache (url, response) VALUES (?, ?)",
                ("https://api.ror.org/organizations/09cached01", json.dumps({"id": "https://ror.org/09cached01", "status": "v1"})),
            )
            conn.execute(
                "INSERT INTO ror_api_cache (url, response) VALUES (?, ?)",
                ("https://api.ror.org/v2/organizations/09cached01", json.dumps({"id": "https://ror.org/09cached01", "status": "v2"})),
            )
            conn.execute(
                "INSERT INTO ror_api_cache (url, response) VALUES (?, ?)",
                ("https://api.ror.org/v2/organizations/09v2only02", json.dumps({"id": "https://ror.org/09v2only02", "status": "active"})),
            )
            conn.execute(
                "INSERT INTO ror_api_cache (url, response) VALUES (?, ?)",
                ("https://api.ror.org/organizations/05a28rw58", json.dumps({"id": "https://ror.org/05a28rw58", "status": "stale"})),
            )
        ror_client.load_ror_dump_records(_sample_ror_records(), source="unit-test", version="v2")
        loaded = ror_client.load_local_ror_profiles(["05a28rw58", "09cached01", "09v2only02", "00absent00"])
        self.assertEqual(set(loaded), {"05a28rw58", "09cached01", "09v2only02"})
        self.assertEqual(loaded["05a28rw58"]["status"], "active")
        self.assertEqual(loaded["09cached01"]["status"], "v2")
        self.assertEqual(loaded["09v2only02"]["status"], "active")


class RepoWiringAndRawBenchmarkTests(unittest.TestCase):
    def setUp(self):
        _env.fresh_staging()
        with db_conn.open_staging() as conn:
            conn.executemany(
                "INSERT INTO papers (paper_id, title, year, venue_id, venue_name, topics) VALUES (?, ?, 2025, 'S4210195673', 'PRX Quantum', 'T10020')",
                [("P1", "Paper 1"), ("P2", "Paper 2")],
            )
            conn.executemany(
                "INSERT INTO institutions (inst_id, ror, openalex_id, display_name, location_code, canonical_inst_id) VALUES (?, ?, ?, ?, ?, ?)",
                [
                    ("I_RAW", "01raw", "I_RAW", "Raw Inst", "US", "I_CANON"),
                    ("I_CANON", "01canon", "I_CANON", "Canon Inst", "US", None),
                ],
            )
            # A2 has already been merged into A1 in staging (post-merge state).
            conn.executemany(
                "INSERT INTO authors (author_id, name, orcid, canonical_author_id) VALUES (?, ?, ?, ?)",
                [
                    ("A1", "Alice Smith", "0000-0001-0000-0001", None),
                    ("A2", "A. Smith", "0000-0001-0000-0001", "A1"),
                    ("A3", "Bob Jones", "0000-0001-0000-0002", None),
                ],
            )
            # A1 on P1 has no OpenAlex inst, but recovered_affiliations gives I_RAW (whose canonical is I_CANON).
            # A2 on P2 has I_CANON directly and coauthors with A3.
            conn.executemany(
                "INSERT INTO authorships (paper_id, author_id, openalex_author_id, openalex_institution_id) VALUES (?, ?, ?, ?)",
                [
                    ("P1", "A1", "A1", None),
                    ("P1", "A3", "A3", "I_CANON"),
                    ("P2", "A2", "A2", "I_CANON"),
                    ("P2", "A3", "A3", "I_CANON"),
                ],
            )
            conn.execute(
                "INSERT INTO recovered_affiliations (paper_id, author_id, inst_id, raw_string, method) VALUES (?, ?, ?, ?, ?)",
                ("P1", "A1", "I_RAW", "Canon Inst, USA", "same string"),
            )

    def test_recovered_affiliations_flow_into_author_records_and_inst_histories(self):
        by_id = {r.id: r for r in build_author_records(use_canonical=False)}
        self.assertIn("I_CANON", by_id["A1"].inst_ids)

        histories = {(r[0], r[1]): r[4] for r in get_author_inst_histories()}
        # A1 (canonical for A1+A2) has P1 (via recovered_affiliations -> I_CANON) and P2 (via A2 -> I_CANON).
        self.assertEqual(histories[("A1", "I_CANON")], 2)

    def test_use_canonical_false_preserves_merged_child_features_for_measure_merges(self):
        merged_view = {r.id: r for r in build_author_records(use_canonical=True)}
        self.assertEqual(merged_view["A2"].paper_ids, set())

        raw_view = {r.id: r for r in build_author_records(use_canonical=False)}
        self.assertEqual(raw_view["A1"].paper_ids, {"P1"})
        self.assertEqual(raw_view["A2"].paper_ids, {"P2"})
        self.assertEqual(raw_view["A1"].inst_ids, {"I_CANON"})
        self.assertEqual(raw_view["A2"].inst_ids, {"I_CANON"})
        self.assertEqual(raw_view["A1"].coauthors, {"A3"})
        self.assertEqual(raw_view["A2"].coauthors, {"A3"})


class StagingAnalyzeOptimizeTests(unittest.TestCase):
    def test_import_and_merge_entities_populate_staging_sqlite_stat1(self):
        import importlib
        import sys

        _env.fresh_staging()
        with db_conn.open_staging() as conn:
            conn.execute(
                "INSERT INTO papers (paper_id, title, year, venue_id, venue_name, total_authors) "
                "VALUES ('W1', 'Quantum Test', 2025, 'S4210195673', 'PRX Quantum', 1)"
            )
            conn.execute("INSERT INTO authors (author_id, name) VALUES ('A1', 'Alice Smith')")
            conn.execute("INSERT INTO institutions (inst_id, display_name, location_code, openalex_location_code) "
                         "VALUES ('I1', 'MIT', 'XA', 'XA')")
            conn.execute(
                "INSERT INTO authorships (paper_id, author_id, openalex_author_id, openalex_institution_id) "
                "VALUES ('W1', 'A1', 'A1', 'I1')"
            )
            # Mark all shards in the scratch scope as fetched so import.main() needs 0 network calls.
            scope = load_scope()
            for v in scope.venues:
                tf = scope.topic_filter(v)
                for yr in scope.years:
                    conn.execute(
                        "INSERT INTO fetch_shards (venue_id, year, topic_filter, expected, papers, fetched_at) "
                        "VALUES (?, ?, ?, 1, 1, '2026-01-01T00:00:00Z')",
                        (v.openalex_id, yr, tf),
                    )

        import_mod = importlib.import_module("pipeline.scripts.import")
        with mock.patch.object(sys, "argv", ["import.py", "--dry-run"]):
            self.assertEqual(import_mod.main(), 0)
        with db_conn.open_staging() as conn:
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            self.assertNotIn("sqlite_stat1", tables)

        with mock.patch.object(sys, "argv", ["import.py"]):
            self.assertEqual(import_mod.main(), 0)
        with db_conn.open_staging() as conn:
            stat_after_import = conn.execute("SELECT COUNT(*) FROM sqlite_stat1").fetchone()[0]
            self.assertGreater(stat_after_import, 0)
            conn.execute("DELETE FROM sqlite_stat1")

        # merge_entities.main() refreshes sqlite_stat1 at the end of a full pass.
        merge_mod = importlib.import_module("pipeline.scripts.merge_entities")
        with mock.patch.object(merge_mod, "MERGES_FILE", str(_env.SCRATCH / "nonexistent_merges.json")):
            merge_mod.main()
        with db_conn.open_staging() as conn:
            stat_after_merge = conn.execute("SELECT COUNT(*) FROM sqlite_stat1").fetchone()[0]
            self.assertGreater(stat_after_merge, 0)


if __name__ == "__main__":
    unittest.main()
