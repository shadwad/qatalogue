"""Offline mocked tests for single-pass OpenAlex import, enhanced arXiv matching,
Crossref/ORCID/INSPIRE CC0 gap-filling, and Nature / APS OA short-DOI / Europe PMC / PubMed article types."""
import importlib
import json
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

import _env

_env.init()
from pipeline.clients import (
    arxiv_oai_client,
    crossref_client,
    datacite_client,
    europepmc_client,
    inspire_client,
    openaire_client,
    orcid_client,
    pubmed_client,
    retraction_watch_client,
)
from pipeline.core.scope import Venue
from pipeline.db import connection as db_conn
from pipeline.enrichment import article_types, common
from pipeline.scripts import classify_articles, enrich_papers

import_script = importlib.import_module("pipeline.scripts.import")


def _serve_json(test_case: unittest.TestCase, routes: dict[str, tuple[int, dict]]):
    seen: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            seen.append(self.path)
            status, payload = routes.get(self.path, (404, {}))
            body = json.dumps(payload).encode("utf-8") if payload is not None else b""
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    test_case.addCleanup(lambda: (httpd.shutdown(), httpd.server_close()))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return f"http://127.0.0.1:{httpd.server_port}", seen


class SinglePassImportTests(unittest.TestCase):
    def setUp(self):
        _env.fresh_staging()

    def test_write_shard_populates_paper_text_is_retracted_and_raw_author_name(self):
        venue = Venue("S4210195673", "PRX Quantum", True, "10.1103")
        works = [{
            "id": "https://openalex.org/W9001",
            "title": "Fault-Tolerant Surface Codes",
            "publication_year": 2026,
            "doi": "https://doi.org/10.1103/aaaa-bbbb",
            "topics": [{"id": "https://openalex.org/T10020", "display_name": "QIST", "score": 0.99}],
            "type": "article",
            "type_crossref": "journal-article",
            "is_retracted": True,
            "abstract_inverted_index": {"We": [0], "demonstrate": [1], "codes.": [2]},
            "keywords": [{"display_name": "surface code", "score": 0.9}],
            "concepts": [{"id": "https://openalex.org/C1", "display_name": "Quantum", "level": 1, "score": 0.8}],
            "locations": [{"landing_page_url": "https://arxiv.org/abs/2601.01234v2"}],
            "authorships": [{
                "author": {
                    "id": "https://openalex.org/A5001",
                    "display_name": "Anonymous",
                    "orcid": "https://orcid.org/0000-0001-0000-0001",
                },
                "raw_author_name": "Nora Patel",
                "raw_affiliation_strings": ["MIT, Cambridge, MA"],
                "institutions": [],
                "affiliations": [],
            }],
        }]
        with db_conn.open_staging() as conn:
            import_script.write_shard(conn, venue, 2026, "T10020", works, 1)
            raw_name = conn.execute("SELECT raw_author_name FROM authorships WHERE paper_id='W9001'").fetchone()[0]
            pt = conn.execute(
                "SELECT abstract_openalex, arxiv_id, work_type, is_retracted, openalex_status FROM paper_text WHERE paper_id='W9001'"
            ).fetchone()
        self.assertEqual(raw_name, "Nora Patel")
        self.assertEqual(pt, ("We demonstrate codes.", "2601.01234", "article", 1, "ok"))

    def test_write_shard_preserves_metadata_stores_refs_and_dedups_same_paper_authors(self):
        venue = Venue("S4210195673", "PRX Quantum", True, "10.1103")
        works_first = [{
            "id": "https://openalex.org/W9100",
            "title": "Paper One",
            "publication_year": 2025,
            "doi": "https://doi.org/10.1103/prxquantum.6.010301",
            "topics": [{"id": "https://openalex.org/T10020", "display_name": "QIST", "score": 0.9}],
            "type": "article",
            "referenced_works": ["https://openalex.org/W100", "https://openalex.org/W200"],
            "authorships": [
                {
                    "author": {"id": "https://openalex.org/A10", "display_name": "Mingwei Lin", "orcid": "https://orcid.org/0000-0001-0000-0002"},
                    "raw_author_name": "Mingwei Lin",
                    "raw_affiliation_strings": ["TU Delft"],
                    "institutions": [{"id": "https://openalex.org/I10", "display_name": "TU Delft", "ror": "https://ror.org/02e2c7k09", "country_code": "NL"}],
                    "affiliations": [],
                },
                # Duplicate OpenAlex entry for the exact same author without ORCID on the same paper.
                {
                    "author": {"id": "https://openalex.org/A999", "display_name": "Mingwei Lin", "orcid": None},
                    "raw_author_name": "Mingwei Lin",
                    "raw_affiliation_strings": ["QuTech"],
                    "institutions": [],
                    "affiliations": [],
                },
            ],
        }]
        # Second paper in a later shard returns NULL ORCID, Anonymous name, and NULL ROR/location for existing entities.
        works_second = [{
            "id": "https://openalex.org/W9101",
            "title": "Paper Two",
            "publication_year": 2026,
            "doi": "https://doi.org/10.1103/prxquantum.7.010302",
            "topics": [{"id": "https://openalex.org/T10020", "display_name": "QIST", "score": 0.9}],
            "type": "article",
            "authorships": [{
                "author": {"id": "https://openalex.org/A10", "display_name": "Anonymous", "orcid": None},
                "raw_author_name": None,
                "raw_affiliation_strings": ["TU Delft"],
                "institutions": [{"id": "https://openalex.org/I10", "display_name": "TU Delft", "ror": None, "country_code": None}],
                "affiliations": [],
            }],
        }]
        with db_conn.open_staging() as conn:
            import_script.write_shard(conn, venue, 2025, "T10020", works_first, 1)
            import_script.write_shard(conn, venue, 2026, "T10020", works_second, 1)
            total_auths = conn.execute("SELECT total_authors FROM papers WHERE paper_id='W9100'").fetchone()[0]
            auth_ids = [r[0] for r in conn.execute("SELECT DISTINCT author_id FROM authorships WHERE paper_id='W9100'")]
            refs = json.loads(conn.execute("SELECT referenced_works FROM paper_text WHERE paper_id='W9100'").fetchone()[0])
            a10 = conn.execute("SELECT name, orcid FROM authors WHERE author_id='A10'").fetchone()
            i10 = conn.execute("SELECT display_name, ror, location_code FROM institutions WHERE inst_id='I10'").fetchone()
        self.assertEqual(total_auths, 1)
        self.assertEqual(auth_ids, ["A10"])
        self.assertEqual(refs, ["W100", "W200"])
        self.assertEqual(a10, ("Mingwei Lin", "0000-0001-0000-0002"))
        self.assertEqual(i10, ("TU Delft", "02e2c7k09", "NL"))

    def test_write_shard_persists_dates_biblio_pmids_grants_order_location_codes_and_cleans_orphans(self):
        venue = Venue("S4210195673", "PRX Quantum", True, "10.1103")
        work_keep = {
            "id": "https://openalex.org/W9200",
            "title": "New Single-Pass Fields",
            "publication_year": 2025,
            "publication_date": "2025-07-14",
            "doi": "https://doi.org/10.1103/prxquantum.6.030301",
            "biblio": {"first_page": "030301", "last_page": "030315"},
            "ids": {
                "openalex": "https://openalex.org/W9200",
                "pmid": "https://pubmed.ncbi.nlm.nih.gov/39123456",
                "pmcid": "https://www.ncbi.nlm.nih.gov/pmc/articles/PMC11223344",
            },
            "grants": [
                {"funder": "https://openalex.org/F4320306076", "funder_display_name": "NSF", "award_id": "PHY-2201111"},
                {"funder": "https://openalex.org/F4320306076", "funder_display_name": "NSF", "award_id": None},
            ],
            "topics": [{"id": "https://openalex.org/T10020", "display_name": "QIST", "score": 0.9}],
            "type": "article",
            "authorships": [
                {
                    "author": {"id": "https://openalex.org/A20", "display_name": "Alice Smith"},
                    "raw_affiliation_strings": ["MIT, USA"],
                    "countries": ["US"],
                    "institutions": [],
                    "affiliations": [],
                },
                {
                    "author": {"id": "https://openalex.org/A21", "display_name": "Bob Jones"},
                    "raw_affiliation_strings": ["ETH Zurich, Switzerland"],
                    "countries": ["CH", "DE"],
                    "institutions": [{"id": "https://openalex.org/I21", "display_name": "ETH Zurich", "country_code": "CH"}],
                    "affiliations": [],
                },
            ],
        }
        work_gone = {
            "id": "https://openalex.org/W9201",
            "title": "Paper To Vanish On Refresh",
            "publication_year": 2025,
            "doi": "https://doi.org/10.1103/prxquantum.6.030399",
            "type": "article",
            "authorships": [],
        }
        with db_conn.open_staging() as conn:
            import_script.write_shard(conn, venue, 2025, "T10020", [work_keep, work_gone], 2)
            # Populate downstream tables for W9201 so refresh orphan cleanup is exercised.
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS paper_publisher_types (paper_id TEXT PRIMARY KEY, source TEXT, status TEXT);
                CREATE TABLE IF NOT EXISTS paper_classes (paper_id TEXT PRIMARY KEY, kind TEXT, is_research INTEGER, reason TEXT);
                CREATE TABLE IF NOT EXISTS paper_scope (paper_id TEXT PRIMARY KEY, in_scope INTEGER NOT NULL, p_scope REAL, reason TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS paper_subtopics (paper_id TEXT, subtopic_id TEXT);
                CREATE TABLE IF NOT EXISTS paper_platforms (paper_id TEXT, platform_id TEXT);
            """)
            conn.execute("INSERT INTO paper_embeddings VALUES ('W9201', 'm', 'h', 2, X'0000000000000000')")
            conn.execute("INSERT INTO paper_publisher_types VALUES ('W9201', 'aps', 'ok')")
            conn.execute("INSERT INTO paper_classes VALUES ('W9201', 'research', 1, '')")
            conn.execute("INSERT INTO paper_scope VALUES ('W9201', 1, 0.9, 'model')")
            conn.execute("INSERT INTO paper_subtopics VALUES ('W9201', 'S1')")
            conn.execute("INSERT INTO paper_platforms VALUES ('W9201', 'P1')")
            conn.execute("INSERT INTO duplicate_papers VALUES ('W9201', 'W9200', '10.1103/x')")
            conn.execute("INSERT INTO recovered_affiliations VALUES ('W9201', 'A20', 'I21', 's', 'm')")
            conn.execute("INSERT INTO anomalous_affiliations VALUES ('W9201', 'A20', 20, 'exploded')")
            conn.commit()

            # Refetch shard with only W9200 -> W9201 must be removed from every downstream table.
            import_script.write_shard(conn, venue, 2025, "T10020", [work_keep], 1)
            paper_meta = conn.execute(
                "SELECT publication_date, first_page, last_page, pmid, pmcid FROM papers WHERE paper_id='W9200'"
            ).fetchone()
            grants = json.loads(conn.execute("SELECT grants FROM paper_text WHERE paper_id='W9200'").fetchone()[0])
            auth_rows = conn.execute(
                "SELECT author_id, author_order, openalex_location_codes FROM authorships WHERE paper_id='W9200' ORDER BY author_order"
            ).fetchall()
            for tbl in (
                "papers", "paper_text", "authorships", "paper_embeddings", "paper_publisher_types",
                "paper_classes", "paper_scope", "paper_subtopics", "paper_platforms", "duplicate_papers",
                "recovered_affiliations", "anomalous_affiliations",
            ):
                cnt = conn.execute(f"SELECT COUNT(*) FROM {tbl} WHERE paper_id='W9201'").fetchone()[0]
                self.assertEqual(cnt, 0, f"orphan row left in {tbl}")

        self.assertEqual(paper_meta, ("2025-07-14", "030301", "030315", "39123456", "PMC11223344"))
        self.assertEqual(grants, [["F4320306076", "PHY-2201111"]])
        self.assertEqual(
            [(aid, order, json.loads(c)) for aid, order, c in auth_rows],
            [("A20", 0, ["US"]), ("A21", 1, ["CH", "DE"])],
        )

    def test_fetch_shard_merges_two_precision_queries_and_tracks_shortfall(self):
        import_script = importlib.import_module("pipeline.scripts.import")
        from pipeline.core.scope import Venue

        venue = Venue("S4210237713", "Physical Review B", True, "10.1103")
        tf = "any:T10020|T10682;primary:T11414|T11804"
        urls = import_script.shard_urls(venue, 2025, tf)
        self.assertEqual(len(urls), 2)
        self.assertIn("topics.id:T10020%7CT10682", urls[0])
        self.assertIn("primary_topic.id:T11414%7CT11804", urls[1])

        w1 = {"id": "https://openalex.org/W1", "title": "Core only"}
        w2 = {"id": "https://openalex.org/W2", "title": "Overlap"}
        w3 = {"id": "https://openalex.org/W3", "title": "Primary adjacent"}
        client = mock.Mock()
        # Overlap W2 appears in both queries; subquery 2 reports 1 missing work (expected 3, returned 2).
        client.fetch_all.side_effect = [([w1, w2], 2), ([w2, w3], 3)]
        works, expected = import_script.fetch_shard(client, venue, 2025, tf)
        self.assertEqual([w["id"] for w in works], [w1["id"], w2["id"], w3["id"]])
        self.assertEqual(expected, 4)  # 3 unique works + 1 shortfall from subquery 2


class ArxivVerificationTests(unittest.TestCase):
    SAMPLE_XML = b"""<?xml version="1.0" encoding="UTF-8"?>
    <feed xmlns="http://www.w3.org/2005/Atom" xmlns:arxiv="http://arxiv.org/schemas/atom">
      <entry>
        <id>http://arxiv.org/abs/2401.00001v2</id>
        <title>Many-body quantum state tomography with neural networks</title>
        <summary>We reconstruct quantum states using RBMs.</summary>
        <author><name>Marco Conti</name></author>
        <author><name>Robert G. Foster</name></author>
        <arxiv:doi>10.1038/s41567-024-00001-1</arxiv:doi>
        <arxiv:primary_category term="quant-ph"/>
        <category term="quant-ph"/>
        <category term="cond-mat.dis-nn"/>
      </entry>
      <entry>
        <id>http://arxiv.org/abs/2501.00002v1</id>
        <title>High-Rate Four Photon Subtraction from Squeezed Vacuum: Preparing Cat State for Optical Quantum Computing</title>
        <summary>Experimental cat state generation.</summary>
        <author><name>Alice Zhang</name></author>
        <author><name>Bob Chen</name></author>
        <arxiv:primary_category term="quant-ph"/>
        <category term="quant-ph"/>
      </entry>
    </feed>"""

    def test_parse_and_verify_by_doi_and_author_overlap(self):
        feed = enrich_papers.parse_arxiv_feed(self.SAMPLE_XML)
        rec1 = feed["2401.00001"]
        self.assertEqual(rec1["doi"], "10.1038/s41567-024-00001-1")
        self.assertEqual(rec1["authors"], ["Marco Conti", "Robert G. Foster"])

        # Exact DOI rescues even a heavily renamed title.
        ok, _sim, why = enrich_papers.verify_arxiv_match("Completely Renamed Published Title", "10.1038/s41567-024-00001-1", set(), rec1)
        self.assertTrue(ok)
        self.assertEqual(why, "doi")

        # Edited title below 0.6 is rescued when author surnames match >=50% and sim >= 0.35.
        rec2 = feed["2501.00002"]
        ok2, sim2, why2 = enrich_papers.verify_arxiv_match(
            "Four-photon subtraction from picosecond squeezed vacuum demonstrating Wigner negativity",
            "10.1103/other",
            {"zhang", "chen"},
            rec2,
        )
        self.assertTrue(ok2)
        self.assertLess(sim2, 0.6)
        self.assertEqual(why2, "authors+title")

        # Unrelated paper with different authors & DOI stays rejected.
        ok3, _sim3, why3 = enrich_papers.verify_arxiv_match(
            "Four-photon subtraction from picosecond squeezed vacuum demonstrating Wigner negativity",
            "10.1103/other",
            {"smith", "jones"},
            rec2,
        )
        self.assertFalse(ok3)
        self.assertEqual(why3, "mismatch")


class ExternalCC0ClientsAndEnrichmentTests(unittest.TestCase):
    def setUp(self):
        _env.fresh_staging()
        _env.fresh_cache()

    def test_crossref_backfills_affiliations_anonymous_name_orcid_abstract_and_retraction(self):
        with db_conn.open_staging() as conn:
            conn.execute("INSERT INTO papers (paper_id, title, year, venue_id, venue_name, doi) VALUES ('W1', 'Test', 2026, 'S24807848', 'Physical Review Letters', '10.1103/abcd-efgh')")
            conn.execute("INSERT INTO authors (author_id, name, orcid) VALUES ('A1', 'Anonymous', '0000-0001-2345-6789')")
            conn.execute("INSERT INTO authors (author_id, name, orcid) VALUES ('A2', 'Bob Smith', NULL)")
            conn.executemany(
                "INSERT INTO authorships (paper_id, author_id, openalex_author_id, openalex_institution_id) VALUES (?, ?, ?, NULL)",
                [("W1", "A1", "A1"), ("W1", "A2", "A2")],
            )

        base_url, seen = _serve_json(self, {
            "/works/10.1103%2Fabcd-efgh": (200, {
                "message": {
                    "abstract": "<jats:p>Abstract: We show <jats:italic>clean</jats:italic> results.</jats:p>",
                    "update-to": [{"type": "retraction"}],
                    "author": [
                        {
                            "given": "Alice",
                            "family": "Wonder",
                            "ORCID": "https://orcid.org/0000-0001-2345-6789",
                            "affiliation": [{"name": "MIT, Cambridge, MA, USA"}],
                        },
                        {
                            "given": "Bob",
                            "family": "Smith",
                            "ORCID": "http://orcid.org/0000-0002-9999-888X",
                            "affiliation": [{"name": "ETH Zurich, Switzerland"}],
                        },
                    ],
                },
            }),
        })
        orig = crossref_client.CROSSREF_WORKS_URL
        crossref_client.CROSSREF_WORKS_URL = f"{base_url}/works"
        try:
            client = crossref_client.CrossrefClient(pause=0)
            enrich_papers.enrich_crossref(refresh=False, limit=None, client=client)
            # Second call with refresh=True must hit api_cache.db (no extra HTTP request).
            enrich_papers.enrich_crossref(refresh=True, limit=None, client=client)
        finally:
            crossref_client.CROSSREF_WORKS_URL = orig

        self.assertEqual(len(seen), 1)
        with db_conn.open_staging() as conn:
            pt = conn.execute("SELECT abstract_crossref, is_retracted FROM paper_text WHERE paper_id='W1'").fetchone()
            a1 = conn.execute("SELECT raw_author_name, raw_affiliation_strings FROM authorships WHERE paper_id='W1' AND author_id='A1'").fetchone()
            a2_orcid = conn.execute("SELECT orcid FROM authors WHERE author_id='A2'").fetchone()[0]
        self.assertEqual(pt, ("We show clean results.", 1))
        self.assertEqual(a1[0], "Alice Wonder")
        self.assertEqual(json.loads(a1[1]), ["MIT, Cambridge, MA, USA"])
        self.assertEqual(a2_orcid, "0000-0002-9999-888X")

    def test_orcid_resolves_anonymous_and_cyrillic_names_and_extracts_work_dois(self):
        with db_conn.open_staging() as conn:
            conn.execute("INSERT INTO papers (paper_id, title, year, venue_id, venue_name) VALUES ('W1', 'T', 2026, 'S24807848', 'PRL')")
            conn.executemany(
                "INSERT INTO authors (author_id, name, orcid) VALUES (?, ?, ?)",
                [("A1", "Anonymous", "0000-0001-1111-2222"), ("A2", "А. Б. Петров", "0000-0001-0000-0003")],
            )
            conn.executemany(
                "INSERT INTO authorships (paper_id, author_id, openalex_author_id) VALUES ('W1', ?, ?)",
                [("A1", "A1"), ("A2", "A2")],
            )

        base_url, _ = _serve_json(self, {
            "/0000-0001-1111-2222/person": (200, {
                "name": {"given-names": {"value": "Nora"}, "family-name": {"value": "Patel"}},
            }),
            "/0000-0001-0000-0003/person": (200, {
                "name": {"given-names": {"value": "А. Б."}, "family-name": {"value": "Петров"}},
                "other-names": {"other-name": [{"content": "A. B. Petrov"}]},
            }),
            "/0000-0001-1111-2222/works": (200, {
                "group": [{"external-ids": {"external-id": [{"external-id-type": "doi", "external-id-value": "https://doi.org/10.1103/TEST"}]}}],
            }),
        })
        orig = orcid_client.ORCID_API_BASE
        orcid_client.ORCID_API_BASE = base_url
        try:
            oc = orcid_client.OrcidClient(pause=0)
            enrich_papers.enrich_orcid(refresh=False, limit=None, client=oc)
            dois = orcid_client.extract_work_dois(oc.fetch_works("0000-0001-1111-2222"))
        finally:
            orcid_client.ORCID_API_BASE = orig

        self.assertEqual(dois, {"10.1103/test"})
        with db_conn.open_staging() as conn:
            names = dict(conn.execute("SELECT author_id, raw_author_name FROM authorships WHERE paper_id='W1'").fetchall())
        self.assertEqual(names, {"A1": "Nora Patel", "A2": "A. B. Petrov"})

    def test_inspire_backfills_arxiv_id_and_affiliations(self):
        with db_conn.open_staging() as conn:
            conn.execute("INSERT INTO papers (paper_id, title, year, venue_id, venue_name, doi) VALUES ('W1', 'T', 2026, 'S24807848', 'PRL', '10.1103/abcd-1234')")
            conn.execute("INSERT INTO authors (author_id, name, orcid) VALUES ('A1', 'Jane Doe', NULL)")
            conn.execute("INSERT INTO authorships (paper_id, author_id, openalex_author_id, openalex_institution_id) VALUES ('W1', 'A1', 'A1', NULL)")

        base_url, _ = _serve_json(self, {
            "/literature?q=doi%3A%2210.1103%2Fabcd-1234%22&size=1": (200, {
                "hits": {"hits": [{
                    "metadata": {
                        "arxiv_eprints": [{"value": "2602.09999v1"}],
                        "authors": [{
                            "full_name": "Doe, Jane",
                            "first_name": "Jane",
                            "last_name": "Doe",
                            "ids": [{"schema": "ORCID", "value": "0000-0003-4444-5555"}],
                            "affiliations": [{"value": "Caltech, Pasadena, CA"}],
                        }],
                    },
                }]},
            }),
        })
        orig = inspire_client.INSPIRE_LIT_URL
        inspire_client.INSPIRE_LIT_URL = f"{base_url}/literature"
        try:
            enrich_papers.enrich_inspire(refresh=False, limit=None, client=inspire_client.InspireClient(pause=0))
        finally:
            inspire_client.INSPIRE_LIT_URL = orig

        with db_conn.open_staging() as conn:
            ax = conn.execute("SELECT arxiv_id FROM paper_text WHERE paper_id='W1'").fetchone()[0]
            aff = conn.execute("SELECT raw_affiliation_strings FROM authorships WHERE paper_id='W1' AND author_id='A1'").fetchone()[0]
            oid = conn.execute("SELECT orcid FROM authors WHERE author_id='A1'").fetchone()[0]
        self.assertEqual(ax, "2602.09999")
        self.assertEqual(json.loads(aff), ["Caltech, Pasadena, CA"])
        self.assertEqual(oid, "0000-0003-4444-5555")


class ExpandedArticleTypeFetchersTests(unittest.TestCase):
    def setUp(self):
        _env.fresh_staging()
        _env.fresh_cache()

    def test_aps_handles_oa_short_dois_and_backfills_ccby_affiliations(self):
        with db_conn.open_staging() as conn:
            article_types.ensure_table(conn)
            conn.execute("INSERT INTO papers (paper_id, title, year, venue_id, venue_name, doi) VALUES ('W_SHORT', 'T', 2026, 'S4210195673', 'PRX Quantum', '10.1103/aaaa-bbbb')")
            conn.execute("INSERT INTO authors (author_id, name, orcid) VALUES ('A1', 'Jane Doe', NULL)")
            conn.execute("INSERT INTO authorships (paper_id, author_id, openalex_author_id, openalex_institution_id) VALUES ('W_SHORT', 'A1', 'A1', NULL)")

        base_url, seen = _serve_json(self, {
            "/10.1103/aaaa-bbbb": (200, {
                "data": {
                    "articleType": "perspective",
                    "type": "article",
                    "rights": {"licenses": [{"url": "https://creativecommons.org/licenses/by/4.0/"}]},
                    "affiliations": [{"id": "a1", "name": "University of Oxford, UK"}],
                    "authors": [{"name": "Jane Doe", "firstname": "Jane", "surname": "Doe", "affiliationIds": ["a1"]}],
                },
            }),
        })
        orig_base = article_types.APS_HARVEST_BASE
        orig_delay = article_types.APS_DELAY
        article_types.APS_HARVEST_BASE = base_url
        article_types.APS_DELAY = 0
        try:
            with db_conn.open_staging() as conn:
                article_types.run_aps(conn, journals_mode="open", refresh=False, limit=None)
        finally:
            article_types.APS_HARVEST_BASE = orig_base
            article_types.APS_DELAY = orig_delay

        self.assertEqual(seen, ["/10.1103/aaaa-bbbb"])
        with db_conn.open_staging() as conn:
            pt = conn.execute("SELECT source, publisher_type, status FROM paper_publisher_types WHERE paper_id='W_SHORT'").fetchone()
            aff = conn.execute("SELECT raw_affiliation_strings FROM authorships WHERE paper_id='W_SHORT' AND author_id='A1'").fetchone()[0]
        self.assertEqual(pt, ("aps", "perspective", "ok"))
        self.assertEqual(json.loads(aff), ["University of Oxford, UK"])

    def test_nature_includes_legacy_dois_and_excludes_d41586_and_europepmc_handles_science(self):
        with db_conn.open_staging() as conn:
            article_types.ensure_table(conn)
            conn.executemany(
                "INSERT INTO papers (paper_id, title, year, venue_id, venue_name, doi) VALUES (?, 'T', 2017, ?, ?, ?)",
                [
                    ("W_LEG", "S137773608", "Nature", "10.1038/nature00001"),
                    ("W_NEWS", "S137773608", "Nature", "10.1038/d41586-024-00001-1"),
                    ("W_SCI", "S3880285", "Science", "10.1126/science.aaa0070"),
                ],
            )
            todo_nat = article_types.todo_for(conn, ("10.1038/",), False, None, exclude_prefixes=("10.1038/d41586-",))
            self.assertEqual([r[0] for r in todo_nat], ["W_LEG"])

        base_url, _ = _serve_json(self, {
            "/search?query=DOI%3A%2210.1126%2Fscience.aaa0070%22&resultType=core&format=json": (200, {
                "resultList": {"result": [{"doi": "10.1126/science.aaa0070", "pubTypeList": {"pubType": ["Journal Article", "Review"]}}]},
            }),
            "/search?query=DOI%3A%2210.1038%2Fnature00001%22&resultType=core&format=json": (200, {
                "resultList": {"result": [{"doi": "10.1038/nature00001", "pubTypeList": {"pubType": ["research-article", "Journal Article"]}}]},
            }),
        })
        orig_epmc = europepmc_client.EUROPEPMC_SEARCH_URL
        europepmc_client.EUROPEPMC_SEARCH_URL = f"{base_url}/search"
        try:
            with db_conn.open_staging() as conn:
                article_types.run_europepmc(conn, refresh=False, limit=None, client=europepmc_client.EuropePmcClient(pause=0))
                rows = dict(conn.execute("SELECT paper_id, publisher_type FROM paper_publisher_types").fetchall())
        finally:
            europepmc_client.EUROPEPMC_SEARCH_URL = orig_epmc

        self.assertEqual(rows, {"W_SCI": "Review", "W_LEG": "research-article"})
        self.assertEqual(classify_articles.publisher_kind("europepmc", "research-article"), "research")
        self.assertEqual(classify_articles.publisher_kind("europepmc", "Review"), "review")
        self.assertEqual(classify_articles.publisher_kind("europepmc", "News"), "news")
        self.assertEqual(classify_articles.publisher_kind("europepmc", "Published Erratum"), "erratum")


class EnrichmentClientsAndCachingTests(unittest.TestCase):
    def setUp(self):
        _env.fresh_staging()
        _env.fresh_cache()

    def test_crossref_backfills_exploded_affiliations_and_reference_count(self):
        with db_conn.open_staging() as conn:
            conn.execute("INSERT INTO papers (paper_id, title, year, venue_id, venue_name, doi) VALUES ('W_EXP', 'Exploded', 2026, 'S24807848', 'PRL', '10.1103/boom-1234')")
            conn.execute("INSERT INTO authors (author_id, name, orcid) VALUES ('A_EXP', 'Jane Doe', NULL)")
            for idx in range(17):
                conn.execute(
                    "INSERT INTO authorships (paper_id, author_id, openalex_author_id, openalex_institution_id) VALUES ('W_EXP', 'A_EXP', 'A_EXP', ?)",
                    (f"I_{idx}",),
                )

        base_url, _ = _serve_json(self, {
            "/works/10.1103%2Fboom-1234": (200, {
                "message": {
                    "reference-count": 42,
                    "author": [{
                        "given": "Jane",
                        "family": "Doe",
                        "affiliation": [{"name": "University of Granada, Spain"}],
                    }],
                },
            }),
        })
        orig = crossref_client.CROSSREF_WORKS_URL
        crossref_client.CROSSREF_WORKS_URL = f"{base_url}/works"
        try:
            enrich_papers.enrich_crossref(refresh=False, limit=None, client=crossref_client.CrossrefClient(pause=0))
        finally:
            crossref_client.CROSSREF_WORKS_URL = orig

        with db_conn.open_staging() as conn:
            ref_cnt = conn.execute("SELECT reference_count FROM paper_text WHERE paper_id='W_EXP'").fetchone()[0]
            clean_aff = conn.execute("SELECT clean_affiliation_strings FROM authorships WHERE paper_id='W_EXP' AND author_id='A_EXP' LIMIT 1").fetchone()[0]
        self.assertEqual(ref_cnt, 42)
        self.assertEqual(json.loads(clean_aff), ["University of Granada, Spain"])

    def test_orcid_overwrites_nonlatin_raw_name_expands_initials_and_caches_conflicts(self):
        with db_conn.open_staging() as conn:
            conn.execute("INSERT INTO papers (paper_id, title, year, venue_id, venue_name) VALUES ('W1', 'T', 2026, 'S24807848', 'PRL')")
            conn.executemany(
                "INSERT INTO authors (author_id, name, orcid) VALUES (?, ?, ?)",
                [
                    ("A_CYR", "И. П. Иванов", "0000-0001-0000-0011"),
                    ("A_INIT", "K. Weber", "0000-0001-0000-0012"),
                    ("A_C1", "Arthur C. Grant", "0000-0001-0000-0013"),
                    ("A_C2", "David Park", "0000-0001-0000-0013"),
                ],
            )
            # Pre-populate raw_author_name with Cyrillic to verify enrich_orcid overwrites non-Latin raw_author_name.
            conn.execute(
                "INSERT INTO authorships (paper_id, author_id, openalex_author_id, raw_author_name) VALUES ('W1', 'A_CYR', 'A_CYR', 'И. П. Иванов')"
            )

        base_url, seen = _serve_json(self, {
            "/0000-0001-0000-0011/person": (200, {
                "name": {"given-names": {"value": "I. P."}, "family-name": {"value": "Ivanov"}},
            }),
            "/0000-0001-0000-0012/person": (200, {
                "name": {"given-names": {"value": "Klaus"}, "family-name": {"value": "Weber"}},
            }),
            "/0000-0001-0000-0013/record": (200, {
                "person": {
                    "name": {"given-names": {"value": "Arthur C."}, "family-name": {"value": "Grant"}},
                },
                "activities-summary": {
                    "works": {
                        "group": [{"external-ids": {"external-id": [{"external-id-type": "doi", "external-id-value": "10.1103/x"}]}}],
                    },
                },
            }),
        })
        orig = orcid_client.ORCID_API_BASE
        orcid_client.ORCID_API_BASE = base_url
        try:
            enrich_papers.enrich_orcid(refresh=False, limit=None, expand_initials=True, client=orcid_client.OrcidClient(pause=0))
            cached_person = orcid_client.get_cached_person("0000-0001-0000-0013")
            cached_dois = orcid_client.extract_work_dois(orcid_client.get_cached_works("0000-0001-0000-0013"))
        finally:
            orcid_client.ORCID_API_BASE = orig

        with db_conn.open_staging() as conn:
            latin_map = dict(conn.execute("SELECT author_id, orcid_latin_name FROM authors").fetchall())
            raw_cyr = conn.execute("SELECT raw_author_name FROM authorships WHERE author_id='A_CYR'").fetchone()[0]
        self.assertEqual(latin_map["A_CYR"], "I. P. Ivanov")
        self.assertEqual(latin_map["A_INIT"], "Klaus Weber")
        self.assertEqual(raw_cyr, "I. P. Ivanov")
        self.assertIn("/0000-0001-0000-0013/record", seen)
        self.assertNotIn("/0000-0001-0000-0013/person", seen)
        self.assertNotIn("/0000-0001-0000-0013/works", seen)
        self.assertEqual(orcid_client.extract_person_names(cached_person)["full_name"], "Arthur C. Grant")
        self.assertEqual(cached_dois, {"10.1103/x"})

    def test_inspire_covers_qst_and_stores_abstract_fallback(self):
        with db_conn.open_staging() as conn:
            conn.execute("INSERT INTO papers (paper_id, title, year, venue_id, venue_name, doi) VALUES ('W_QST', 'T', 2025, 'S4210177720', 'QST', '10.1088/2058-9565/ae1234')")
        base_url, _ = _serve_json(self, {
            "/literature?q=doi%3A%2210.1088%2F2058-9565%2Fae1234%22&size=1": (200, {
                "hits": {"hits": [{"metadata": {
                    "arxiv_eprints": [{"value": "2501.00001v2"}],
                    "abstracts": [{"value": "INSPIRE fallback abstract text."}],
                }}]},
            }),
        })
        orig = inspire_client.INSPIRE_LIT_URL
        inspire_client.INSPIRE_LIT_URL = f"{base_url}/literature"
        try:
            enrich_papers.enrich_inspire(refresh=False, limit=None, client=inspire_client.InspireClient(pause=0))
        finally:
            inspire_client.INSPIRE_LIT_URL = orig

        with db_conn.open_staging() as conn:
            row = conn.execute("SELECT arxiv_id, abstract_fallback FROM paper_text WHERE paper_id='W_QST'").fetchone()
        self.assertEqual(row, ("2501.00001", "INSPIRE fallback abstract text."))

    def test_datacite_and_openaire_resolve_canonical_doi_and_arxiv_id(self):
        with db_conn.open_staging() as conn:
            conn.execute("INSERT INTO papers (paper_id, title, year, venue_id, venue_name, doi) VALUES ('W_REPO', 'T', 2025, 'S4210195673', 'PRX Quantum', '10.18154/rwth-2025-00001')")
            conn.execute("INSERT INTO papers (paper_id, title, year, venue_id, venue_name, doi) VALUES ('W_OAI', 'T2', 2025, 'S4210195673', 'PRX Quantum', '10.5281/zenodo.9999')")

        base_url, _ = _serve_json(self, {
            "/dois/10.18154%2Frwth-2025-00001": (200, {
                "data": {"attributes": {"relatedIdentifiers": [
                    {"relatedIdentifier": "10.1103/PRXQuantum.6.020301", "relatedIdentifierType": "DOI", "relationType": "IsVariantFormOf"},
                    {"relatedIdentifier": "arXiv:2502.12345v1", "relatedIdentifierType": "arXiv", "relationType": "IsVersionOf"},
                ]}},
            }),
            "/researchProducts?pid=10.5281%2Fzenodo.9999&pageSize=1": (200, {
                "results": [{"pids": [
                    {"scheme": "doi", "value": "10.5281/zenodo.9999"},
                    {"scheme": "doi", "value": "10.1103/prxquantum.6.030303"},
                    {"scheme": "arXiv", "value": "2503.54321"},
                ]}],
            }),
        })
        orig_dc = datacite_client.DATACITE_DOIS_URL
        orig_oai = openaire_client.OPENAIRE_PRODUCTS_URL
        datacite_client.DATACITE_DOIS_URL = f"{base_url}/dois"
        openaire_client.OPENAIRE_PRODUCTS_URL = f"{base_url}/researchProducts"
        try:
            enrich_papers.enrich_datacite(refresh=False, limit=None, client=datacite_client.DataCiteClient(pause=0))
            enrich_papers.enrich_openaire(refresh=False, limit=None, client=openaire_client.OpenAireClient(pause=0))
        finally:
            datacite_client.DATACITE_DOIS_URL = orig_dc
            openaire_client.OPENAIRE_PRODUCTS_URL = orig_oai

        with db_conn.open_staging() as conn:
            r1 = conn.execute("SELECT canonical_doi, arxiv_id FROM paper_text WHERE paper_id='W_REPO'").fetchone()
            r2 = conn.execute("SELECT canonical_doi, arxiv_id FROM paper_text WHERE paper_id='W_OAI'").fetchone()
        self.assertEqual(r1, ("10.1103/prxquantum.6.020301", "2502.12345"))
        self.assertEqual(r2, ("10.1103/prxquantum.6.030303", "2503.54321"))

    def test_retraction_watch_csv_indexes_and_prioritizes_retractions(self):
        with tempfile.TemporaryDirectory() as td:
            csv_path = Path(td) / "rw.csv"
            csv_path.write_text(
                "OriginalPaperDOI,RetractionNature,Reason,RetractionDate\n"
                "10.1038/s41586-021-00001-1,Correction,+Error,2022-01-01\n"
                "https://doi.org/10.1038/s41586-021-00001-1,Retraction,+Falsification,2023-05-05\n"
                "Unavailable,Retraction,+Noise,2023-01-01\n",
                encoding="utf-8",
            )
            n = retraction_watch_client.import_retraction_watch_csv(csv_path)
        self.assertEqual(n, 1)
        self.assertTrue(retraction_watch_client.has_retraction_watch())
        found = retraction_watch_client.lookup_retractions(["10.1038/s41586-021-00001-1", "10.1103/missing"])
        self.assertEqual(set(found), {"10.1038/s41586-021-00001-1"})
        self.assertEqual(found["10.1038/s41586-021-00001-1"]["nature"], "Retraction")

    def test_pubmed_client_parses_and_resolves_article_types_and_epmc_saves_abstract_fallback(self):
        esearch_xml = b"<eSearchResult><IdList><Id>123456</Id></IdList></eSearchResult>"
        efetch_xml = b"""<PubmedArticleSet><PubmedArticle>
            <MedlineCitation><Article><PublicationTypeList>
                <PublicationType>Journal Article</PublicationType>
                <PublicationType>News</PublicationType>
            </PublicationTypeList></Article></MedlineCitation>
            <PubmedData><ArticleIdList><ArticleId IdType="doi">10.1126/science.aaa9503</ArticleId></ArticleIdList></PubmedData>
        </PubmedArticle></PubmedArticleSet>"""
        self.assertEqual(pubmed_client.parse_esearch_pmids(esearch_xml), ["123456"])
        parsed = pubmed_client.parse_efetch_pubtypes(efetch_xml)
        self.assertEqual(parsed, {"10.1126/science.aaa9503": ["Journal Article", "News"]})
        self.assertEqual(pubmed_client.extract_article_type(parsed["10.1126/science.aaa9503"])[0], "News")

        # Europe PMC article types only (abstractText is stripped and never stored/cached)
        with db_conn.open_staging() as conn:
            article_types.ensure_table(conn)
            conn.execute("INSERT INTO papers (paper_id, title, year, venue_id, venue_name, doi) VALUES ('W_EP', 'T', 2024, 'S3880285', 'Science', '10.1126/science.xyz')")
        base_url, epmc_seen = _serve_json(self, {
            "/search?query=DOI%3A%2210.1126%2Fscience.xyz%22&resultType=core&format=json": (200, {
                "resultList": {"result": [{
                    "doi": "10.1126/science.xyz",
                    "pubTypeList": {"pubType": ["research-article"]},
                    "abstractText": "<p>Europe PMC fallback abstract.</p>",
                }]},
            }),
        })
        orig_epmc = europepmc_client.EUROPEPMC_SEARCH_URL
        europepmc_client.EUROPEPMC_SEARCH_URL = f"{base_url}/search"
        ep_client = europepmc_client.EuropePmcClient(pause=0)
        try:
            with db_conn.open_staging() as conn:
                article_types.run_europepmc(conn, refresh=False, limit=None, client=ep_client)
                ptype = conn.execute(
                    "SELECT publisher_type FROM paper_publisher_types WHERE paper_id='W_EP'"
                ).fetchone()
                ab_row = conn.execute("SELECT abstract_fallback FROM paper_text WHERE paper_id='W_EP'").fetchone()
            cached = ep_client.fetch_by_doi("10.1126/science.xyz")
        finally:
            europepmc_client.EUROPEPMC_SEARCH_URL = orig_epmc
        self.assertEqual(ptype, ("research-article",))
        self.assertTrue(ab_row is None or ab_row[0] is None)
        self.assertIsNotNone(cached)
        self.assertNotIn("abstractText", cached)
        self.assertEqual(len(epmc_seen), 1)

    def test_arxiv_oai_offline_lookup_and_token_jaccard_verification(self):
        oai_xml = b"""<?xml version="1.0" encoding="UTF-8"?>
        <OAI-PMH xmlns="http://www.openarchives.org/OAI/2.0/">
          <ListRecords>
            <record>
              <header><identifier>oai:arXiv.org:2403.00002</identifier></header>
              <metadata>
                <arXiv xmlns="http://arxiv.org/OAI/arXiv/">
                  <id>2403.00002</id>
                  <title>Exciton-Plasmon Coupling Mediated Superior Photoresponse in 2D Hybrid Phototransistors</title>
                  <abstract>We study exciton-plasmon coupling.</abstract>
                  <categories>quant-ph cond-mat.mes-hall</categories>
                  <doi>10.1103/PhysRevApplied.20.000001</doi>
                  <authors><author><keyname>Smith</keyname><forenames>Alice</forenames></author></authors>
                </arXiv>
              </metadata>
            </record>
            <resumptionToken/>
          </ListRecords>
        </OAI-PMH>"""
        recs, token = arxiv_oai_client.parse_oai_page(oai_xml)
        self.assertIsNone(token)
        self.assertEqual(arxiv_oai_client.save_arxiv_records(recs), 1)

        # Reordered-clause title matches via token Jaccard even without DOI match.
        ok, sim, why = enrich_papers.verify_arxiv_match(
            "Superior Photoresponse Mediated by Exciton-Plasmon Coupling in 2D Hybrid Phototransistors",
            "10.1103/different",
            set(),
            recs[0],
        )
        self.assertTrue(ok)
        self.assertGreaterEqual(sim, 0.6)
        self.assertEqual(why, "title")

        # enrich_arxiv resolves offline from local OAI dump with zero HTTP calls.
        with db_conn.open_staging() as conn:
            conn.execute("INSERT INTO papers (paper_id, title, year, venue_id, venue_name, doi) VALUES ('W_AX', 'Superior Photoresponse Mediated by Exciton-Plasmon Coupling in 2D Hybrid Phototransistors', 2023, 'S2764453006', 'PRApplied', '10.1103/physrevapplied.20.000001')")
            conn.execute("INSERT INTO paper_text (paper_id, arxiv_id) VALUES ('W_AX', '2403.00002')")
        with mock.patch.object(enrich_papers, "request") as mocked_http:
            enrich_papers.enrich_arxiv(refresh=False, limit=None)
            mocked_http.assert_not_called()
        with db_conn.open_staging() as conn:
            st_row = conn.execute("SELECT arxiv_status, arxiv_primary FROM paper_text WHERE paper_id='W_AX'").fetchone()
        self.assertEqual(st_row, ("ok", "quant-ph"))


class CrossSourceEnrichmentTests(unittest.TestCase):
    def setUp(self):
        _env.fresh_staging()
        _env.fresh_cache()

    def test_crossref_extracts_rors_correction_preprint_grants_refs_and_uses_canonical_doi(self):
        with db_conn.open_staging() as conn:
            conn.execute(
                "INSERT INTO papers (paper_id, title, year, venue_id, venue_name, doi) "
                "VALUES ('W_CAN', 'Repo Paper', 2025, 'S4210195673', 'PRX Quantum', '10.18154/rwth-2025-9999')"
            )
            conn.execute("INSERT INTO paper_text (paper_id, canonical_doi) VALUES ('W_CAN', '10.1103/prxquantum.6.010301')")
            conn.execute("INSERT INTO authors (author_id, name, orcid) VALUES ('A1', 'Jane Doe', NULL)")
            conn.execute(
                "INSERT INTO authorships (paper_id, author_id, openalex_author_id, openalex_institution_id) "
                "VALUES ('W_CAN', 'A1', 'A1', NULL)"
            )

        msg = {
            "update-to": [{"type": "erratum"}],
            "relation": {"has-preprint": [{"id-type": "doi", "id": "10.48550/arXiv.2501.55555v2"}]},
            "funder": [{"DOI": "10.13039/100000001", "name": "NSF", "award": ["PHY-1734006", "OMA-2016245"]}],
            "reference": [{"DOI": "10.1103/PhysRevLett.100.010101"}, {"DOI": "https://doi.org/10.1038/nature12345"}],
            "author": [{
                "given": "Jane",
                "family": "Doe",
                "affiliation": [{
                    "name": "ETH Zurich, Switzerland",
                    "id": [{"id": "https://ror.org/05a28rw58", "id-type": "ROR"}],
                }],
            }],
        }
        self.assertTrue(crossref_client.extract_is_correction(msg))
        self.assertEqual(crossref_client.extract_preprint_arxiv(msg), "2501.55555")
        self.assertEqual(
            crossref_client.extract_reference_dois(msg),
            ["10.1103/physrevlett.100.010101", "10.1038/nature12345"],
        )

        base_url, seen = _serve_json(self, {
            "/works/10.1103%2Fprxquantum.6.010301": (200, {"message": msg}),
        })
        orig = crossref_client.CROSSREF_WORKS_URL
        crossref_client.CROSSREF_WORKS_URL = f"{base_url}/works"
        try:
            enrich_papers.enrich_crossref(refresh=False, limit=None, client=crossref_client.CrossrefClient(pause=0))
        finally:
            crossref_client.CROSSREF_WORKS_URL = orig

        self.assertEqual(seen, ["/works/10.1103%2Fprxquantum.6.010301"])
        with db_conn.open_staging() as conn:
            pt = conn.execute(
                "SELECT arxiv_id, is_erratum_crossref, grants FROM paper_text WHERE paper_id='W_CAN'"
            ).fetchone()
            rors = conn.execute(
                "SELECT clean_affiliation_rors FROM authorships WHERE paper_id='W_CAN' AND author_id='A1'"
            ).fetchone()[0]
        self.assertEqual(pt[0], "2501.55555")
        self.assertEqual(pt[1], 1)
        self.assertEqual(json.loads(pt[2]), [["10.13039/100000001", "OMA-2016245"], ["10.13039/100000001", "PHY-1734006"]])
        self.assertEqual(json.loads(rors), ["05a28rw58"])

    def test_positional_alignment_rescues_anonymous_and_same_surname_while_blocking_reordered(self):
        with db_conn.open_staging() as conn:
            conn.executemany(
                "INSERT INTO papers (paper_id, title, year, venue_id, venue_name) VALUES (?, 'T', 2025, 'V1', 'PRX Quantum')",
                [("W_ANON",), ("W_SAME",), ("W_REV",)],
            )
            conn.executemany(
                "INSERT INTO authors (author_id, name, orcid) VALUES (?, ?, NULL)",
                [
                    ("A_S1", "Alice Smith"), ("A_AN", "Anonymous"), ("A_B1", "Bob Jones"),
                    ("A_W1", "J. Wang"), ("A_W2", "J. Wang"),
                    ("A_AN2", "Anonymous"),
                ],
            )
            conn.executemany(
                "INSERT INTO authorships (paper_id, author_id, openalex_author_id, openalex_institution_id, author_order) "
                "VALUES (?, ?, ?, NULL, ?)",
                [
                    ("W_ANON", "A_S1", "A_S1", 0), ("W_ANON", "A_AN", "A_AN", 1), ("W_ANON", "A_B1", "A_B1", 2),
                    ("W_SAME", "A_W1", "A_W1", 0), ("W_SAME", "A_W2", "A_W2", 1), ("W_SAME", "A_S1", "A_S1", 2),
                    ("W_REV", "A_S1", "A_S1", 0), ("W_REV", "A_AN2", "A_AN2", 1), ("W_REV", "A_B1", "A_B1", 2),
                ],
            )
            ext_anon = [
                {"name": "Alice Smith", "given": "Alice", "family": "Smith", "orcid": None, "affiliations": ["MIT"]},
                {"name": "Carol Lee", "given": "Carol", "family": "Lee", "orcid": "0000-0002-1111-2222", "affiliations": ["Caltech"]},
                {"name": "Bob Jones", "given": "Bob", "family": "Jones", "orcid": None, "affiliations": ["ETH Zurich"]},
            ]
            ext_same = [
                {"name": "Jun Wang", "given": "Jun", "family": "Wang", "orcid": None, "affiliations": ["MIT"]},
                {"name": "Jie Wang", "given": "Jie", "family": "Wang", "orcid": None, "affiliations": ["ETH Zurich"]},
                {"name": "Alice Smith", "given": "Alice", "family": "Smith", "orcid": None, "affiliations": ["Oxford"]},
            ]
            ext_rev = list(reversed(ext_anon))

            common.backfill_paper_authors(conn, "W_ANON", ext_anon)
            common.backfill_paper_authors(conn, "W_SAME", ext_same)
            common.backfill_paper_authors(conn, "W_REV", ext_rev)

            anon_row = conn.execute(
                "SELECT a.raw_author_name, a.raw_affiliation_strings, au.orcid "
                "FROM authorships a JOIN authors au USING (author_id) "
                "WHERE a.paper_id='W_ANON' AND a.author_id='A_AN'"
            ).fetchone()
            same_rows = dict(conn.execute(
                "SELECT author_id, raw_affiliation_strings FROM authorships WHERE paper_id='W_SAME' AND author_id IN ('A_W1', 'A_W2')"
            ).fetchall())
            rev_row = conn.execute(
                "SELECT raw_author_name, raw_affiliation_strings FROM authorships WHERE paper_id='W_REV' AND author_id='A_AN2'"
            ).fetchone()

        self.assertEqual(anon_row[0], "Carol Lee")
        self.assertEqual(json.loads(anon_row[1]), ["Caltech"])
        self.assertEqual(anon_row[2], "0000-0002-1111-2222")
        self.assertEqual(json.loads(same_rows["A_W1"]), ["MIT"])
        self.assertEqual(json.loads(same_rows["A_W2"]), ["ETH Zurich"])
        self.assertEqual(rev_row, (None, None))

    def test_orcid_record_identifiers_employments_pairwise_and_same_paper_conflicts(self):
        sample_rec = {
            "person": {
                "name": {"given-names": {"value": "John"}, "family-name": {"value": "Smith"}},
                "other-names": {"other-name": [{"content": "Johnny Smith"}, {"content": "J. A. Smith"}]},
            },
            "activities-summary": {
                "works": {
                    "group": [{
                        "work-summary": [{
                            "external-ids": {
                                "external-id": [
                                    {"external-id-type": "doi", "external-id-value": "https://doi.org/10.1103/PRXQuantum.5.010301"},
                                    {"external-id-type": "arxiv", "external-id-value": "arXiv:2401.12345v2"},
                                    {"external-id-type": "doi", "external-id-value": "10.48550/arXiv.2402.54321"},
                                ],
                            },
                        }],
                    }],
                },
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
                                },
                            },
                        }],
                    }],
                },
            },
        }
        self.assertEqual(orcid_client.extract_other_names(sample_rec), ["Johnny Smith", "J. A. Smith"])
        self.assertEqual(
            orcid_client.extract_work_identifiers(sample_rec),
            {
                "dois": {"10.1103/prxquantum.5.010301", "10.48550/arxiv.2402.54321"},
                "arxiv_ids": {"2401.12345", "2402.54321"},
            },
        )
        self.assertEqual(orcid_client.extract_employment_rors(sample_rec), {"05a28rw58"})

        # Pairwise conflict behind initials bridge ("J. Smith") + same-paper duplicate-ORCID pair.
        with db_conn.open_staging() as conn:
            conn.execute("INSERT INTO papers (paper_id, title, year, venue_id, venue_name) VALUES ('W_DUP', 'T', 2025, 'V1', 'PRL')")
            conn.executemany(
                "INSERT INTO authors (author_id, name, orcid) VALUES (?, ?, ?)",
                [
                    ("A_BR0", "J. Smith", "0000-0001-0000-1111"),
                    ("A_BR1", "John Smith", "0000-0001-0000-1111"),
                    ("A_BR2", "Jane Smith", "0000-0001-0000-1111"),
                    ("A_SP1", "Alice Chen", "0000-0001-0000-2222"),
                    ("A_SP2", "A. Chen", "0000-0001-0000-2222"),
                ],
            )
            conn.executemany(
                "INSERT INTO authorships (paper_id, author_id, openalex_author_id) VALUES ('W_DUP', ?, ?)",
                [("A_SP1", "A_SP1"), ("A_SP2", "A_SP2")],
            )

        base_url, seen = _serve_json(self, {
            "/0000-0001-0000-1111/record": (200, sample_rec),
            "/0000-0001-0000-2222/record": (200, sample_rec),
        })
        orig = orcid_client.ORCID_API_BASE
        orcid_client.ORCID_API_BASE = base_url
        try:
            enrich_papers.enrich_orcid(refresh=False, limit=None, client=orcid_client.OrcidClient(pause=0))
        finally:
            orcid_client.ORCID_API_BASE = orig

        self.assertEqual(sorted(seen), ["/0000-0001-0000-1111/record", "/0000-0001-0000-2222/record"])

    def test_inspire_and_article_types_use_canonical_doi_and_pubmed_batches_pmids_without_authors(self):
        with db_conn.open_staging() as conn:
            article_types.ensure_table(conn)
            conn.executemany(
                "INSERT INTO papers (paper_id, title, year, venue_id, venue_name, doi, pmid) VALUES (?, 'T', 2025, ?, ?, ?, ?)",
                [
                    ("W_INSP", "S4210195673", "PRX Quantum", "10.5281/zenodo.111", None),
                    ("W_PMID", "S3880285", "Science", "10.1126/science.pm1", "39000001"),
                    ("W_NOPMID", "S3880285", "Science", "10.1126/science.pm2", None),
                ],
            )
            conn.execute("INSERT INTO paper_text (paper_id, canonical_doi) VALUES ('W_INSP', '10.1103/prxquantum.6.040404')")
            conn.execute("INSERT INTO authors (author_id, name) VALUES ('A_PM', 'Anonymous')")
            conn.execute("INSERT INTO authorships (paper_id, author_id, openalex_author_id) VALUES ('W_PMID', 'A_PM', 'A_PM')")

            aps_todo = article_types.todo_for_aps(conn, "open", refresh=False, limit=None)
            self.assertEqual(aps_todo, [("W_INSP", "10.1103/prxquantum.6.040404")])

        # INSPIRE queries canonical_doi instead of zenodo DOI.
        insp_base, insp_seen = _serve_json(self, {
            "/literature?q=doi%3A%2210.1103%2Fprxquantum.6.040404%22&size=1": (200, {
                "hits": {"hits": [{"metadata": {"arxiv_eprints": [{"value": "2504.01010"}]}}]},
            }),
        })
        orig_insp = inspire_client.INSPIRE_LIT_URL
        inspire_client.INSPIRE_LIT_URL = f"{insp_base}/literature"
        try:
            enrich_papers.enrich_inspire(refresh=False, limit=None, client=inspire_client.InspireClient(pause=0))
        finally:
            inspire_client.INSPIRE_LIT_URL = orig_insp
        self.assertEqual(len(insp_seen), 1)
        with db_conn.open_staging() as conn:
            self.assertEqual(conn.execute("SELECT arxiv_id FROM paper_text WHERE paper_id='W_INSP'").fetchone()[0], "2504.01010")

        # PubMed XML mock server: direct efetch for W_PMID (zero esearch for 39000001), esearch+efetch for W_NOPMID.
        pm_seen: list[str] = []
        efetch_pm1 = b"""<PubmedArticleSet><PubmedArticle>
            <MedlineCitation>
                <PMID>39000001</PMID>
                <Article>
                    <Abstract><AbstractText>Build-time PubMed abstract only.</AbstractText></Abstract>
                    <AuthorList><Author><LastName>Leak</LastName><ForeName>Never</ForeName><AffiliationInfo><Affiliation>Secret</Affiliation></AffiliationInfo></Author></AuthorList>
                    <PublicationTypeList><PublicationType>Journal Article</PublicationType></PublicationTypeList>
                </Article>
                <CommentsCorrectionsList>
                    <CommentsCorrections RefType="RetractionIn"><RefSource>Science. 2026</RefSource><PMID>39999999</PMID></CommentsCorrections>
                </CommentsCorrectionsList>
            </MedlineCitation>
            <PubmedData><ArticleIdList><ArticleId IdType="doi">10.1126/science.pm1</ArticleId></ArticleIdList></PubmedData>
        </PubmedArticle></PubmedArticleSet>"""
        esearch_pm2 = b"<eSearchResult><IdList><Id>39000002</Id></IdList></eSearchResult>"
        efetch_pm2 = b"""<PubmedArticleSet><PubmedArticle>
            <MedlineCitation>
                <PMID>39000002</PMID>
                <Article><PublicationTypeList><PublicationType>News</PublicationType></PublicationTypeList></Article>
            </MedlineCitation>
            <PubmedData><ArticleIdList><ArticleId IdType="doi">10.1126/science.pm2</ArticleId></ArticleIdList></PubmedData>
        </PubmedArticle></PubmedArticleSet>"""

        class XmlHandler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                pm_seen.append(self.path)
                if "/esearch.fcgi" in self.path:
                    body = esearch_pm2
                elif "id=39000001" in self.path:
                    body = efetch_pm1
                else:
                    body = efetch_pm2
                self.send_response(200)
                self.send_header("Content-Type", "application/xml")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        httpd = ThreadingHTTPServer(("127.0.0.1", 0), XmlHandler)
        self.addCleanup(lambda: (httpd.shutdown(), httpd.server_close()))
        threading.Thread(target=httpd.serve_forever, daemon=True).start()

        orig_pm = pubmed_client.NCBI_EUTILS_BASE
        pubmed_client.NCBI_EUTILS_BASE = f"http://127.0.0.1:{httpd.server_port}"
        try:
            pm_client = pubmed_client.PubMedClient(pause=0)
            with db_conn.open_staging() as conn:
                article_types.run_pubmed(conn, refresh=False, limit=None, client=pm_client)
                ptypes = dict(conn.execute("SELECT paper_id, publisher_type FROM paper_publisher_types").fetchall())
                pt_pm1 = conn.execute("SELECT is_retracted, abstract_fallback FROM paper_text WHERE paper_id='W_PMID'").fetchone()
                pt_pm2 = conn.execute("SELECT abstract_fallback FROM paper_text WHERE paper_id='W_NOPMID'").fetchone()
                # Verify PubMed authors/affiliations were never copied into staging.
                auth_pm1 = conn.execute("SELECT raw_author_name, raw_affiliation_strings FROM authorships WHERE paper_id='W_PMID'").fetchone()
            esearch_calls = [p for p in pm_seen if "/esearch.fcgi" in p]
            parsed_pm1 = pubmed_client.parse_efetch_records(efetch_pm1)
        finally:
            pubmed_client.NCBI_EUTILS_BASE = orig_pm

        # esearch must only be called for W_NOPMID, never for W_PMID.
        self.assertEqual(len(esearch_calls), 1)
        self.assertIn("science.pm2", esearch_calls[0])
        self.assertNotIn("science.pm1", esearch_calls[0])
        self.assertEqual(ptypes, {"W_PMID": "Journal Article", "W_NOPMID": "News"})
        self.assertEqual(pt_pm1, (1, None))
        self.assertTrue(pt_pm2 is None or pt_pm2[0] is None)
        self.assertEqual(auth_pm1, (None, None))
        self.assertNotIn("abstract", parsed_pm1[0])

    def test_arxiv_oai_parses_author_affiliations_and_exposes_physics_sets_preset(self):
        oai_xml = b"""<?xml version="1.0" encoding="UTF-8"?>
        <OAI-PMH xmlns="http://www.openarchives.org/OAI/2.0/">
          <ListRecords>
            <record>
              <header><identifier>oai:arXiv.org:2505.00123</identifier></header>
              <metadata>
                <arXiv xmlns="http://arxiv.org/OAI/arXiv/">
                  <id>2505.00123</id>
                  <title>Quantum Photonics</title>
                  <abstract>Abstract text.</abstract>
                  <categories>quant-ph</categories>
                  <authors>
                    <author><keyname>Smith</keyname><forenames>Alice</forenames><affiliation>ETH Zurich</affiliation></author>
                  </authors>
                </arXiv>
              </metadata>
            </record>
            <resumptionToken/>
          </ListRecords>
        </OAI-PMH>"""
        recs, _ = arxiv_oai_client.parse_oai_page(oai_xml)
        self.assertEqual(recs[0]["author_affiliations"], {"Alice Smith": ["ETH Zurich"]})
        arxiv_oai_client.save_arxiv_records(recs)
        loaded = arxiv_oai_client.lookup_by_ids(["2505.00123"])["2505.00123"]
        self.assertEqual(loaded["author_affiliations"], {"Alice Smith": ["ETH Zurich"]})
        self.assertEqual(arxiv_oai_client.PHYSICS_SETS, ("physics:quant-ph", "physics:cond-mat", "physics:physics"))

    def test_transient_outages_never_stamp_fetched_at_or_negative_cache_and_redacts_keys(self):
        from pipeline.clients import cache_store, http_retry
        from pipeline.clients.openalex_client import OpenAlexClient

        with db_conn.open_staging() as conn:
            article_types.ensure_table(conn)
            conn.execute(
                "INSERT INTO papers (paper_id, title, year, venue_id, venue_name, doi, pmid) "
                "VALUES ('W_OUT', 'Outage Test', 2025, 'S4210195673', 'PRX Quantum', '10.1103/prxquantum.6.999999', '40123456')"
            )
            conn.execute("INSERT INTO authors (author_id, name) VALUES ('A_OUT', 'Jane Doe')")
            conn.execute(
                "INSERT INTO authorships (paper_id, author_id, openalex_author_id, openalex_institution_id) "
                "VALUES ('W_OUT', 'A_OUT', 'A_OUT', NULL)"
            )

        class Down503Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                body = b'{"error": "down"}'
                self.send_response(503)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        httpd_503 = ThreadingHTTPServer(("127.0.0.1", 0), Down503Handler)
        self.addCleanup(lambda: (httpd_503.shutdown(), httpd_503.server_close()))
        threading.Thread(target=httpd_503.serve_forever, daemon=True).start()
        base_url = f"http://127.0.0.1:{httpd_503.server_port}"
        orig_cr = crossref_client.CROSSREF_WORKS_URL
        orig_pm = pubmed_client.NCBI_EUTILS_BASE
        orig_backoff = http_retry.doubling
        crossref_client.CROSSREF_WORKS_URL = f"{base_url}/works"
        pubmed_client.NCBI_EUTILS_BASE = base_url
        try:
            cr = crossref_client.CrossrefClient(pause=0)
            cr.attempts = 2
            cr.backoff = lambda _: 0
            enrich_papers.enrich_crossref(refresh=False, limit=None, client=cr)

            # PubMed failed efetch with secret API key must not cache None, must save 'error', and must not leak key.
            with mock.patch.object(pubmed_client, "doubling", return_value=lambda _: 0):
                pm = pubmed_client.PubMedClient(api_key="SECRET_NCBI_KEY_999", pause=0)
                with self.assertLogs("http", level="WARNING") as cm_http, self.assertLogs("PubMed", level="WARNING") as cm_pm:
                    with db_conn.open_staging() as conn:
                        article_types.run_pubmed(conn, refresh=False, limit=None, client=pm)
            self.assertFalse(any("SECRET_NCBI_KEY_999" in msg for msg in cm_http.output + cm_pm.output))
        finally:
            crossref_client.CROSSREF_WORKS_URL = orig_cr
            pubmed_client.NCBI_EUTILS_BASE = orig_pm
            http_retry.doubling = orig_backoff

        with db_conn.open_staging() as conn:
            cr_ts = conn.execute("SELECT crossref_fetched_at FROM paper_text WHERE paper_id='W_OUT'").fetchone()
            pm_status = conn.execute("SELECT status FROM paper_publisher_types WHERE paper_id='W_OUT'").fetchone()
        self.assertIsNone(cr_ts)
        self.assertEqual(pm_status, ("error",))
        self.assertEqual(cache_store.get_cached("pubmed:pmid:40123456"), (False, None))

        # OpenAlex cursor pagination is used whenever api_key is set, and deterministic sort when absent.
        seen_urls: list[str] = []
        oa_key = OpenAlexClient(email="test@example.org")
        oa_key.api_key = "KEY123"
        oa_key.get_json = lambda u: (seen_urls.append(u), {"meta": {"count": 1, "next_cursor": None}, "results": [{"id": "W1"}]})[1]
        oa_key.fetch_all("https://api.openalex.org/works?per-page=200")
        self.assertTrue(any("cursor=%2A" in u for u in seen_urls))

        seen_nokey: list[str] = []
        oa_nokey = OpenAlexClient(email="test@example.org")
        oa_nokey.api_key = ""
        oa_nokey.get_json = lambda u: (seen_nokey.append(u), {"meta": {"count": 1}, "results": [{"id": "W1"}]})[1]
        oa_nokey.fetch_all("https://api.openalex.org/works?per-page=200")
        self.assertTrue(any("sort=publication_date:asc" in u for u in seen_nokey))

    def test_retraction_watch_chronological_reinstatement_and_re_retraction(self):
        retraction_watch_client.load_retraction_watch_rows([
            {"OriginalPaperDOI": "10.1038/reinstated-1", "RetractionNature": "Retraction", "RetractionDate": "01/15/2022 00:00"},
            {"OriginalPaperDOI": "10.1038/reinstated-1", "RetractionNature": "Reinstatement", "RetractionDate": "06/20/2023 00:00"},
            {"OriginalPaperDOI": "10.1038/reretracted-2", "RetractionNature": "Reinstatement", "RetractionDate": "2022-01-01"},
            {"OriginalPaperDOI": "10.1038/reretracted-2", "RetractionNature": "Retraction", "RetractionDate": "2024-02-01"},
        ], source="unit-test")
        found = retraction_watch_client.lookup_retractions(["10.1038/reinstated-1", "10.1038/reretracted-2"])
        self.assertEqual(found["10.1038/reinstated-1"]["nature"], "Reinstatement")
        self.assertEqual(found["10.1038/reretracted-2"]["nature"], "Retraction")

    def test_import_refresh_preserves_backfill_doi_and_distinct_same_name_coauthors(self):
        venue = Venue("S4210195673", "PRX Quantum", False, "10.1103")
        work_v1 = {
            "id": "https://openalex.org/W_REF1",
            "title": "Refresh Test",
            "publication_year": 2025,
            "doi": "https://doi.org/10.1103/prxquantum.6.010101",
            "type": "article",
            "authorships": [
                {
                    "author": {"id": "https://openalex.org/A_WW1", "display_name": "Wei Wang"},
                    "raw_affiliation_strings": ["MIT, Cambridge, MA"],
                    "institutions": [{"id": "https://openalex.org/I_MIT", "display_name": "MIT", "country_code": "US"}],
                    "affiliations": [],
                },
                {
                    "author": {"id": "https://openalex.org/A_WW2", "display_name": "Wei Wang"},
                    "raw_affiliation_strings": ["Stanford University, CA"],
                    "institutions": [{"id": "https://openalex.org/I_STAN", "display_name": "Stanford", "country_code": "US"}],
                    "affiliations": [],
                },
            ],
        }
        # Refresh drops DOI to None; backfilled clean_affiliation_strings/rors on A_WW1 must survive.
        work_v2 = dict(work_v1, doi=None)
        with db_conn.open_staging() as conn:
            import_script.write_shard(conn, venue, 2025, "", [work_v1], 1)
            conn.execute(
                "UPDATE authorships SET clean_affiliation_strings = ?, clean_affiliation_rors = ? WHERE paper_id='W_REF1' AND author_id='A_WW1'",
                (json.dumps(["MIT Clean"]), json.dumps(["042nb2s44"])),
            )
            conn.execute("UPDATE paper_text SET crossref_fetched_at = '2026-01-01T00:00:00+00:00' WHERE paper_id='W_REF1'")
            conn.commit()
            import_script.write_shard(conn, venue, 2025, "", [work_v2], 1)
            doi = conn.execute("SELECT doi FROM papers WHERE paper_id='W_REF1'").fetchone()[0]
            auth_ids = sorted(r[0] for r in conn.execute("SELECT DISTINCT author_id FROM authorships WHERE paper_id='W_REF1'"))
            backfill = conn.execute(
                "SELECT clean_affiliation_strings, clean_affiliation_rors FROM authorships WHERE paper_id='W_REF1' AND author_id='A_WW1'"
            ).fetchone()
        self.assertEqual(doi, "10.1103/prxquantum.6.010101")
        self.assertEqual(auth_ids, ["A_WW1", "A_WW2"])
        self.assertEqual((json.loads(backfill[0]), json.loads(backfill[1])), (["MIT Clean"], ["042nb2s44"]))

    def test_backfill_overwrites_anonymous_raw_name_guards_orcid_and_arxiv_uses_dice(self):
        with db_conn.open_staging() as conn:
            conn.execute("INSERT INTO papers (paper_id, title, year, venue_id, venue_name) VALUES ('W_BF', 'T', 2025, 'V1', 'PRL')")
            conn.execute("INSERT INTO papers (paper_id, title, year, venue_id, venue_name) VALUES ('W_OTHER', 'T2', 2025, 'V1', 'PRL')")
            conn.executemany(
                "INSERT INTO authors (author_id, name, orcid) VALUES (?, ?, NULL)",
                [("A_AN", "Anonymous"), ("A_CONFL", "Alice Smith")],
            )
            conn.executemany(
                "INSERT INTO authorships (paper_id, author_id, openalex_author_id, raw_author_name, author_order) VALUES (?, ?, ?, ?, ?)",
                [
                    ("W_BF", "A_AN", "A_AN", "Anonymous", 0),
                    ("W_BF", "A_CONFL", "A_CONFL", "Alice Smith", 1),
                    # Same author_id conflated with a completely different person on another paper:
                    ("W_OTHER", "A_CONFL", "A_CONFL", "David Park", 0),
                ],
            )
            stats = common.backfill_paper_authors(conn, "W_BF", [
                {"name": "Carol Lee", "given": "Carol", "family": "Lee", "orcid": None, "affiliations": []},
                {"name": "Alice Smith", "given": "Alice", "family": "Smith", "orcid": "0000-0002-1825-0097", "affiliations": []},
            ])
            raw_an = conn.execute("SELECT raw_author_name FROM authorships WHERE paper_id='W_BF' AND author_id='A_AN'").fetchone()[0]
            confl_orcid = conn.execute("SELECT orcid FROM authors WHERE author_id='A_CONFL'").fetchone()[0]
        self.assertEqual(raw_an, "Carol Lee")
        self.assertEqual(stats["names"], 1)
        self.assertIsNone(confl_orcid)
        self.assertEqual(stats["orcids"], 0)

        # 1-author unrelated arXiv paper sharing only "Wang" with a 10-author paper (with mid-range title sim
        # 0.35 <= sim < 0.60) must be rejected by Dice=2/11 < 0.5 (previously false-positive under shared/min=1/1).
        ok, sim, why = enrich_papers.verify_arxiv_match(
            "Quantum error mitigation protocols for superconducting processors in large arrays",
            "10.1103/a",
            {"wang", "li", "zhang", "chen", "liu", "zhao", "wu", "zhou", "xu", "sun"},
            {"title": "Noise-aware error mitigation protocols for optical photonic gates", "doi": None, "authors": ["Wei Wang"]},
        )
        self.assertGreaterEqual(sim, enrich_papers.ARXIV_AUTHOR_TITLE_MIN)
        self.assertLess(sim, enrich_papers.ARXIV_TITLE_MIN)
        self.assertFalse(ok)
        self.assertEqual(why, "mismatch")

    def test_aps_ccby_strict_filter_and_null_or_non_dict_payloads(self):
        self.assertTrue(article_types._is_aps_ccby({"rights": {"licenses": [{"url": "https://creativecommons.org/licenses/by/4.0/"}]}}))
        self.assertTrue(article_types._is_aps_ccby({"rights": {"licenses": [{"url": "https://creativecommons.org/publicdomain/zero/1.0/"}]}}))
        self.assertFalse(article_types._is_aps_ccby({"rights": {"licenses": [{"url": "https://creativecommons.org/licenses/by-nc/4.0/"}]}}))
        self.assertFalse(article_types._is_aps_ccby({"rights": {"licenses": [{"url": "https://creativecommons.org/licenses/by-nd/4.0/"}]}}))
        self.assertFalse(article_types._is_aps_ccby({"rights": {"licenses": [{"url": "https://creativecommons.org/licenses/by-sa/4.0/"}]}}))
        # Fail closed when non-empty licenses contains a restrictive license even if rightsStatement sounds permissive.
        self.assertFalse(article_types._is_aps_ccby({
            "rights": {
                "licenses": [{"url": "https://creativecommons.org/licenses/by-nc/4.0/"}],
                "rightsStatement": "Creative Commons Attribution 4.0 International",
            },
        }))
        self.assertTrue(article_types._is_aps_ccby({
            "rights": {
                "licenses": [],
                "rightsStatement": "Creative Commons Attribution 4.0 International",
            },
        }))
        self.assertFalse(article_types._is_aps_ccby({
            "rights": {
                "licenses": [],
                "rightsStatement": "Creative Commons Attribution-NonCommercial 4.0",
            },
        }))

        with db_conn.open_staging() as conn:
            article_types.ensure_table(conn)
            conn.executemany(
                "INSERT INTO papers (paper_id, title, year, venue_id, venue_name, doi) VALUES (?, 'T', 2024, ?, ?, ?)",
                [
                    ("W_NAT_NULL", "S4210199999", "Nature", "10.1038/s41586-024-00002-2"),
                    ("W_APS_NULL", "S4210195673", "PRX Quantum", "10.1103/prxquantum.6.010101"),
                ],
            )
            for payload in ('{"data": null}', "[]"):
                with mock.patch.object(article_types, "fetch_with_retry", return_value=(200, payload)):
                    article_types.run_nature(conn, refresh=True, limit=None, api_key="test-key")
                    article_types.run_aps(conn, refresh=True, limit=None, journals_mode="open")

    def test_enrich_crossref_anonymous_raw_name_and_enrich_orcid_raw_name_guards(self):
        with db_conn.open_staging() as conn:
            conn.executemany(
                "INSERT INTO papers (paper_id, title, year, venue_id, venue_name, doi) VALUES (?, 'T', 2025, 'V1', 'PRX Quantum', ?)",
                [
                    ("W_ANON_CR", "10.1103/prxquantum.6.020202"),
                    ("W_OR_GUARD", None),
                ],
            )
            # Paper already has OpenAlex abstract and institution so it only matches the Anonymous raw_author_name filter.
            conn.execute(
                "INSERT INTO paper_text (paper_id, abstract_openalex) VALUES ('W_ANON_CR', 'Existing OpenAlex abstract.')"
            )
            conn.executemany(
                "INSERT INTO authors (author_id, name, orcid) VALUES (?, ?, ?)",
                [
                    ("A_ANON_CR", "Anonymous", None),
                    ("A_CR_CO", "Alice Smith", None),
                    ("A_CONFL_0", "Anonymous", "0000-0002-1111-3333"),
                    ("A_CONFL_1", "Alice Smith", "0000-0002-1111-3333"),
                    ("A_CONFL_2", "David Park", "0000-0002-1111-3333"),
                    ("A_EMAIL", "Anonymous", "0000-0002-4444-5555"),
                ],
            )
            conn.executemany(
                "INSERT INTO authorships (paper_id, author_id, openalex_author_id, openalex_institution_id, raw_author_name, author_order) VALUES (?, ?, ?, ?, ?, ?)",
                [
                    ("W_ANON_CR", "A_ANON_CR", "A_ANON_CR", "I1", "Anonymous", 0),
                    ("W_ANON_CR", "A_CR_CO", "A_CR_CO", "I1", "Alice Smith", 1),
                    ("W_OR_GUARD", "A_CONFL_0", "A_CONFL_0", "I1", "Anonymous", 0),
                    ("W_OR_GUARD", "A_CONFL_1", "A_CONFL_1", "I1", "Alice Smith", 1),
                    ("W_OR_GUARD", "A_CONFL_2", "A_CONFL_2", "I1", "David Park", 2),
                    ("W_OR_GUARD", "A_EMAIL", "A_EMAIL", "I1", "Anonymous", 3),
                ],
            )

        cr_base, cr_seen = _serve_json(self, {
            "/works/10.1103%2Fprxquantum.6.020202": (200, {
                "message": {"author": [
                    {"given": "Nora", "family": "Patel", "affiliation": []},
                    {"given": "Alice", "family": "Smith", "affiliation": []},
                ]},
            }),
        })
        or_base, _ = _serve_json(self, {
            "/0000-0002-1111-3333/record": (200, {
                "person": {"name": {"given-names": {"value": "Alice"}, "family-name": {"value": "Smith"}}},
                "activities-summary": {},
            }),
            "/0000-0002-4444-5555/person": (200, {
                "name": {"credit-name": {"value": "alice@example.com"}},
            }),
        })
        orig_cr, orig_or = crossref_client.CROSSREF_WORKS_URL, orcid_client.ORCID_API_BASE
        crossref_client.CROSSREF_WORKS_URL = f"{cr_base}/works"
        orcid_client.ORCID_API_BASE = or_base
        try:
            enrich_papers.enrich_crossref(refresh=False, limit=None, client=crossref_client.CrossrefClient(pause=0))
            enrich_papers.enrich_orcid(refresh=False, limit=None, client=orcid_client.OrcidClient(pause=0))
        finally:
            crossref_client.CROSSREF_WORKS_URL = orig_cr
            orcid_client.ORCID_API_BASE = orig_or

        self.assertEqual(cr_seen, ["/works/10.1103%2Fprxquantum.6.020202"])
        with db_conn.open_staging() as conn:
            cr_raw = conn.execute("SELECT raw_author_name FROM authorships WHERE author_id='A_ANON_CR'").fetchone()[0]
            confl_raw = conn.execute("SELECT raw_author_name FROM authorships WHERE author_id='A_CONFL_0'").fetchone()[0]
            email_raw = conn.execute("SELECT raw_author_name FROM authorships WHERE author_id='A_EMAIL'").fetchone()[0]
            email_lat = conn.execute("SELECT orcid_latin_name FROM authors WHERE author_id='A_EMAIL'").fetchone()[0]
        self.assertEqual(cr_raw, "Nora Patel")
        self.assertEqual(confl_raw, "Anonymous")
        self.assertEqual(email_raw, "Anonymous")
        self.assertIsNone(email_lat)

    def test_arxiv_oai_main_returns_nonzero_and_marks_partial_on_error(self):
        from pipeline.clients.http_retry import RetriesExhausted

        oai_xml = b"""<?xml version="1.0" encoding="UTF-8"?>
        <OAI-PMH xmlns="http://www.openarchives.org/OAI/2.0/">
          <ListRecords>
            <record>
              <header><identifier>oai:arXiv.org:2505.00999</identifier></header>
              <metadata>
                <arXiv xmlns="http://arxiv.org/OAI/arXiv/">
                  <id>2505.00999</id>
                  <title>Quantum Metrology</title>
                  <abstract>Metrology abstract.</abstract>
                  <categories>quant-ph</categories>
                  <authors><author><keyname>Lee</keyname><forenames>Bob</forenames></author></authors>
                </arXiv>
              </metadata>
            </record>
            <resumptionToken/>
          </ListRecords>
        </OAI-PMH>"""
        recs, _ = arxiv_oai_client.parse_oai_page(oai_xml)
        with (
            mock.patch("sys.argv", ["arxiv_oai_client", "--download", "--sets", "physics:quant-ph"]),
            mock.patch("time.sleep"),
            mock.patch.object(arxiv_oai_client, "request", side_effect=[(recs, "tok1"), RetriesExhausted("down", status=503)]),
        ):
            rc = arxiv_oai_client.main()
        info = arxiv_oai_client.arxiv_dump_info()
        self.assertEqual(rc, 1)
        self.assertEqual(info.get("status"), "partial")
        self.assertNotIn("loaded_at", info)
        self.assertIn("2505.00999", arxiv_oai_client.lookup_by_ids(["2505.00999"]))


class PublisherTypeSourcesTests(unittest.TestCase):
    """paper_publisher_types keeps one row per paper and source (pipeline/enrichment/article_types.py)."""

    def setUp(self):
        _env.fresh_staging()
        _env.fresh_cache()

    class Epmc:
        def __init__(self, *answers):
            self.answers, self.seen, self.bypass = list(answers), [], []

        def fetch_by_doi_result(self, doi, *, bypass_cache=False):
            self.seen.append(doi)
            self.bypass.append(bypass_cache)
            return self.answers.pop(0)

    def test_a_source_asks_again_about_its_own_failures_and_never_replaces_an_earlier_sources_type(self):
        from pipeline.clients.cached_json_client import FetchResult

        with db_conn.open_staging() as conn:
            article_types.ensure_table(conn)
            conn.execute("INSERT INTO papers (paper_id, doi) VALUES ('W_SCI', '10.1126/science.abc')")
            conn.execute("INSERT INTO papers (paper_id, doi) VALUES ('W_NAT', '10.1038/s41567-024-00001-1')")
            article_types.save(conn, "W_NAT", "nature", "OriginalPaper", None, "ok")
            down = self.Epmc(FetchResult("error", http_status=503))
            article_types.run_europepmc(conn, refresh=False, limit=None, client=down)
            self.assertEqual(down.seen, ["10.1126/science.abc"])   # the paper Springer Nature typed is not asked about
            self.assertEqual(down.bypass, [False])
            up = self.Epmc(FetchResult("ok", {"pubTypeList": {"pubType": ["Review"]}}))
            article_types.run_europepmc(conn, refresh=False, limit=None, client=up)
            self.assertEqual(up.seen, ["10.1126/science.abc"])     # the failure is asked about again
            self.assertEqual(up.bypass, [False])
            again = self.Epmc(FetchResult("ok", {"pubTypeList": {"pubType": ["News"]}}))
            article_types.run_europepmc(conn, refresh=True, limit=None, client=again)
            self.assertEqual(again.seen, ["10.1126/science.abc"])  # --refresh asks again, still not about W_NAT
            self.assertEqual(again.bypass, [True])
            rows = sorted(conn.execute("SELECT paper_id, source, publisher_type, status FROM paper_publisher_types"))
        self.assertEqual(rows, [("W_NAT", "nature", "OriginalPaper", "ok"), ("W_SCI", "europepmc", "News", "ok")])

    def test_classification_takes_the_first_source_that_typed_a_paper(self):
        with db_conn.open_staging() as conn:
            article_types.ensure_table(conn)
            conn.execute("INSERT INTO papers (paper_id, title, doi, total_authors) VALUES ('W1', 'Some title', '10.1038/x', 2)")
            article_types.save(conn, "W1", "pubmed", "News", None, "ok")
            article_types.save(conn, "W1", "nature", "Review Article", None, "ok")
            article_types.save(conn, "W1", "europepmc", None, "http 503", "error")
            row = {r["paper_id"]: r for r in classify_articles.load_rows(conn)}["W1"]
        self.assertEqual((row["psource"], row["ptype"]), ("nature", "Review Article"))

    def test_a_table_with_one_row_per_paper_keeps_its_rows(self):
        with db_conn.open_staging() as conn:
            conn.execute("""CREATE TABLE paper_publisher_types (paper_id TEXT PRIMARY KEY, source TEXT NOT NULL,
                            publisher_type TEXT, detail TEXT, status TEXT NOT NULL, fetched_at TEXT NOT NULL)""")
            conn.execute("INSERT INTO paper_publisher_types VALUES ('W1', 'aps', 'article', NULL, 'ok', 't')")
            article_types.ensure_table(conn)
            article_types.save(conn, "W1", "pubmed", "News", None, "ok")
            rows = sorted(conn.execute("SELECT paper_id, source, publisher_type FROM paper_publisher_types"))
        self.assertEqual(rows, [("W1", "aps", "article"), ("W1", "pubmed", "News")])


class ReverseArxivTests(unittest.TestCase):
    def setUp(self):
        _env.fresh_staging()
        _env.fresh_cache()

    def test_each_gap_paper_is_checked_once_whether_or_not_it_is_found(self):
        with db_conn.open_staging() as conn:
            conn.execute("INSERT INTO papers (paper_id, title, year, doi) VALUES "
                         "('W1', 'A fairly long title about entangled photon pairs', 2024, '10.1/one')")
            conn.execute("INSERT INTO paper_text (paper_id) VALUES ('W1')")
        with mock.patch.object(enrich_papers, "request", return_value={}) as http, mock.patch("time.sleep"):
            enrich_papers.enrich_arxiv_reverse(refresh=False, limit=None)
            enrich_papers.enrich_arxiv_reverse(refresh=False, limit=None)
        self.assertEqual(http.call_count, 1)
        with db_conn.open_staging() as conn:
            checked = conn.execute("SELECT arxiv_reverse_checked_at, arxiv_id FROM paper_text WHERE paper_id='W1'").fetchone()
        self.assertIsNotNone(checked[0])
        self.assertIsNone(checked[1])

    def test_a_failed_lookup_is_left_for_the_next_run(self):
        from pipeline.clients.http_retry import RetriesExhausted

        with db_conn.open_staging() as conn:
            conn.execute("INSERT INTO papers (paper_id, title, year) VALUES "
                         "('W1', 'A fairly long title about entangled photon pairs', 2024)")
            conn.execute("INSERT INTO paper_text (paper_id) VALUES ('W1')")
        with mock.patch.object(enrich_papers, "request", side_effect=RetriesExhausted("down", status=503)), \
                mock.patch("time.sleep"):
            enrich_papers.enrich_arxiv_reverse(refresh=False, limit=None)
        with db_conn.open_staging() as conn:
            self.assertIsNone(conn.execute("SELECT arxiv_reverse_checked_at FROM paper_text WHERE paper_id='W1'").fetchone()[0])


if __name__ == "__main__":
    unittest.main()
