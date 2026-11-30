import json
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import _env

_env.init()
from pipeline.clients import retraction_watch_client
from pipeline.clients.cached_json_client import FetchResult
from pipeline.db.connection import get_staging_connection
from pipeline.enrichment import article_types
from pipeline.scripts import classify_articles


def paper_row(**overrides):
    row = {
        "paper_id": "W1",
        "title": "Fault-tolerant surface code threshold",
        "venue": "Physical Review X",
        "doi": "10.1103/physrevx.14.011001",
        "authors": 3,
        "work_type": "article",
        "abstract": "We measure logical error suppression across distance-5 surface codes.",
        "arxiv": None,
        "psource": None,
        "ptype": None,
        "pstatus": None,
    }
    row.update(overrides)
    return row


class ClassifyArticlesTests(unittest.TestCase):
    def test_publisher_kind_nature_and_aps(self):
        self.assertEqual(classify_articles.publisher_kind("nature", "Article"), "research")
        self.assertEqual(classify_articles.publisher_kind("nature", "OriginalPaper"), "research")
        self.assertEqual(classify_articles.publisher_kind("nature", "BriefCommunication"), "research")
        self.assertEqual(classify_articles.publisher_kind("nature", "News & Views"), "news")
        self.assertEqual(classify_articles.publisher_kind("nature", "Review Article"), "review")
        self.assertEqual(classify_articles.publisher_kind("nature", "ReviewPaper"), "review")
        self.assertEqual(classify_articles.publisher_kind("nature", "EditorialNotes"), "editorial")
        self.assertEqual(classify_articles.publisher_kind("aps", "letter"), "research")
        self.assertEqual(classify_articles.publisher_kind("aps", "Comment"), "comment")
        self.assertEqual(classify_articles.publisher_kind("aps", "Erratum"), "erratum")

    def test_text_kind_and_priority_order(self):
        self.assertEqual(classify_articles.text_kind("Tutorial: Quantum Error Correction", ""), ("tutorial", "title"))
        self.assertEqual(classify_articles.text_kind("Quantum Sensing: A Review", ""), ("review", "title"))
        self.assertEqual(classify_articles.text_kind("Some Title", "In this Perspective, we examine trends."), ("perspective", "abstract"))

        # Override beats publisher type; publisher type beats OpenAlex/DOI; OpenAlex beats text heuristics.
        r = paper_row(psource="nature", ptype="Review Article", pstatus="ok", work_type="article")
        self.assertEqual(classify_articles.classify(r, {"kind": "research", "note": "verified"}), ("research", "override: verified"))
        self.assertEqual(classify_articles.classify(r, None)[0], "review")

        self.assertEqual(classify_articles.classify(paper_row(work_type="editorial"), None)[0], "editorial")
        self.assertEqual(classify_articles.classify(paper_row(doi="10.1038/d41586-024-00001-1"), None)[0], "news")
        self.assertEqual(
            classify_articles.classify(paper_row(venue="Science", abstract="Short news teaser."), None)[0],
            "news",
        )
        self.assertEqual(
            classify_articles.classify(paper_row(doi="10.1038/s41567-024-00001-1", abstract="", authors=1), None)[0],
            "perspective",
        )
        self.assertEqual(classify_articles.classify(paper_row(), None), ("research", ""))

    def test_errata_retractions_legacy_nature_and_jst_nist_stubs(self):
        # Curly apostrophe in APS "Publisher’s Note:" + xx99xx DOI + correction abstract.
        self.assertEqual(
            classify_articles.classify(paper_row(title="Publisher\u2019s Note: Driven Open Quantum Systems"), None)[0],
            "erratum",
        )
        self.assertEqual(
            classify_articles.classify(paper_row(doi="10.1103/physrevlett.118.009901", title="Plain Title"), None)[0],
            "erratum",
        )
        self.assertEqual(
            classify_articles.classify(paper_row(abstract="This corrects the article DOI: 10.1103/PhysRevLett.117.000001."), None)[0],
            "erratum",
        )
        self.assertEqual(
            classify_articles.classify(paper_row(abstract="We reply to the claim. This Comment shows that there is no paradox."), None)[0],
            "comment",
        )
        # Retraction beats publisher Article label, while manual override still beats retraction.
        retracted = paper_row(psource="nature", ptype="Article", pstatus="ok", is_retracted=True)
        self.assertEqual(classify_articles.classify(retracted, None), ("erratum", "retracted"))
        self.assertEqual(classify_articles.classify(retracted, {"kind": "research"}), ("research", "override"))
        # Legacy pre-2018 Nature magazine/news DOI.
        self.assertEqual(classify_articles.classify(paper_row(doi="10.1038/500001a", venue="Nature"), None)[0], "news")
        self.assertEqual(classify_articles.classify(paper_row(doi="10.1038/500s1a", venue="Nature"), None)[0], "news")
        # JST machine-translation and no-DOI NIST web-scrape stubs.
        self.assertEqual(
            classify_articles.classify(paper_row(doi="", title="量子速度限界は量子ではない【JST・京大機械翻訳】"), None)[0],
            "other",
        )
        self.assertEqual(
            classify_articles.classify(paper_row(doi="", title="Quantum theory solved by experiment | NIST"), None)[0],
            "other",
        )
        # A real paper with a DOI mentioning NIST is not treated as a stub.
        self.assertEqual(
            classify_articles.classify(paper_row(doi="10.1103/physrevx.7.011001", title="Quantum clocks | NIST"), None)[0],
            "research",
        )

    def test_pubmed_publisher_kind_mapping(self):
        self.assertEqual(classify_articles.publisher_kind("pubmed", "Journal Article"), "research")
        self.assertEqual(classify_articles.publisher_kind("pubmed", "Comparative Study"), "research")
        self.assertEqual(classify_articles.publisher_kind("pubmed", "Retracted Publication"), "erratum")
        self.assertEqual(classify_articles.publisher_kind("pubmed", "Published Erratum"), "erratum")
        self.assertEqual(classify_articles.publisher_kind("pubmed", "Editorial"), "editorial")
        self.assertEqual(classify_articles.publisher_kind("pubmed", "Introductory Journal Article"), "editorial")
        self.assertEqual(classify_articles.publisher_kind("pubmed", "News"), "news")
        self.assertEqual(classify_articles.publisher_kind("pubmed", "Comment"), "comment")
        self.assertEqual(classify_articles.publisher_kind("pubmed", "Letter"), "comment")
        self.assertEqual(classify_articles.publisher_kind("pubmed", "Review"), "review")
        self.assertEqual(classify_articles.publisher_kind("pubmed", "Interview"), "perspective")

    def test_zero_authors_science_news_zero_refs_prefixes_wos_and_staff(self):
        # Zero authors never passes as research, even with a publisher Article label.
        self.assertEqual(classify_articles.classify(paper_row(authors=0), None), ("other", "no authors"))
        self.assertEqual(
            classify_articles.classify(paper_row(authors=0, psource="nature", ptype="Article", pstatus="ok"), None),
            ("other", "no authors"),
        )
        # Science magazine single-author no-abstract no-arXiv journalism.
        self.assertEqual(
            classify_articles.classify(
                paper_row(venue="Science", doi="10.1126/science.aaa0001", authors=1, abstract="", arxiv=None), None
            )[0],
            "news",
        )
        # Multi-author or arXiv-linked Science papers without abstract remain research.
        self.assertEqual(
            classify_articles.classify(
                paper_row(venue="Science", doi="10.1126/science.aaa0001", authors=2, abstract="", arxiv=None), None
            )[0],
            "research",
        )
        self.assertEqual(
            classify_articles.classify(
                paper_row(venue="Science", doi="10.1126/science.aaa0001", authors=1, abstract="", arxiv="1910.01234"), None
            )[0],
            "research",
        )
        # Crossref zero-reference fallback for Nature/Science 1-author no-abstract items.
        self.assertEqual(
            classify_articles.classify(
                paper_row(venue="Nature", doi="10.1038/nature21000", authors=1, abstract="", reference_count=0), None
            )[0],
            "news",
        )
        self.assertEqual(
            classify_articles.classify(
                paper_row(venue="Nature", doi="10.1038/nature21000", authors=1, abstract="", reference_count=25), None
            )[0],
            "research",
        )
        # Title prefixes & QST Focus issues & WoS vol/pg erratum stubs.
        self.assertEqual(
            classify_articles.classify(paper_row(title="Essay: Quantum Sensing for Fundamental Physics"), None)[0],
            "perspective",
        )
        self.assertEqual(
            classify_articles.classify(paper_row(title="Opinion: Democratizing Spin Qubits"), None)[0],
            "perspective",
        )
        self.assertEqual(
            classify_articles.classify(paper_row(title="Viewpoint: Entangling Neutral Atoms"), None)[0],
            "perspective",
        )
        self.assertEqual(
            classify_articles.classify(paper_row(title="Colloquium: Quantum Error Mitigation"), None)[0],
            "review",
        )
        self.assertEqual(
            classify_articles.classify(paper_row(title="Editorial: Ten Years of Quantum Hardware"), None)[0],
            "editorial",
        )
        self.assertEqual(
            classify_articles.classify(
                paper_row(
                    venue="Quantum Science and Technology",
                    doi="10.1088/2058-9565/aa0001",
                    title="Focus on quantum science and technology initiatives around the world",
                ),
                None,
            )[0],
            "editorial",
        )
        self.assertEqual(
            classify_articles.classify(
                paper_row(
                    venue="Physical Review X",
                    doi="10.1103/physrevx.12.011001",
                    title="Focus on quantum trajectories in cavities",
                ),
                None,
            )[0],
            "research",
        )
        self.assertEqual(
            classify_articles.classify(
                paper_row(
                    venue="Nature",
                    doi="",
                    title="Self-verifying variational quantum simulation of lattice models (vol 569, pg 355, 2020)",
                ),
                None,
            ),
            ("erratum", "title: vol/pg erratum stub"),
        )
        # Journal-staff pseudo-affiliations.
        self.assertTrue(
            classify_articles.is_journal_staff_only(
                [["Nature Physics https://www.nature.com/naturephysics", "Nature Physics"]],
                "Nature Physics",
            )
        )
        self.assertFalse(
            classify_articles.is_journal_staff_only(
                [["Nature Physics https://www.nature.com/naturephysics"], ["ETH Zurich"]],
                "Nature Physics",
            )
        )
        self.assertEqual(
            classify_articles.classify(paper_row(journal_staff_only=True), None),
            ("editorial", "journal-staff affiliation"),
        )

    def test_dash_topical_reviews_nature_legacy_stubs_crossref_errata_and_staff_emails(self):
        # Dash-delimited and topical reviews.
        self.assertEqual(
            classify_articles.classify(paper_row(title="Mutually Unbiased Bases in Composite Dimensions – A Review"), None)[0],
            "review",
        )
        self.assertEqual(
            classify_articles.classify(paper_row(title="Quantum detectors—a review"), None)[0],
            "review",
        )
        self.assertEqual(
            classify_articles.classify(paper_row(title="Holographic tensor networks: a topical review"), None)[0],
            "review",
        )
        self.assertEqual(
            classify_articles.classify(paper_row(title="Post-review analysis of Bell violations"), None)[0],
            "research",
        )
        # Legacy Nature news DOI, Nature-portfolio legacy 1-author zero-abstract, empty-DOI Nature item, and 1-page heuristic.
        self.assertEqual(
            classify_articles.classify(paper_row(venue="Nature", doi="10.1038/nature.2017.00001"), None)[0],
            "news",
        )
        self.assertEqual(
            classify_articles.classify(paper_row(venue="Nature Physics", doi="10.1038/nphys0001", authors=1, abstract=""), None)[0],
            "perspective",
        )
        self.assertEqual(
            classify_articles.classify(paper_row(venue="Nature", doi="", title="FATHER OF QUANTUM", authors=1, abstract=""), None)[0],
            "news",
        )
        self.assertEqual(
            classify_articles.classify(
                paper_row(venue="Nature", doi="10.1038/nature21000", authors=1, abstract="", first_page="412", last_page="412"),
                None,
            )[0],
            "news",
        )
        # Dataset stubs, accepted-manuscript stubs, and Crossref update-to corrections.
        self.assertEqual(
            classify_articles.classify(paper_row(title="Numerical data from the manuscript Quantum Spin Chains"), None),
            ("other", "dataset stub"),
        )
        self.assertEqual(
            classify_articles.classify(paper_row(title="Dataset for Entanglement Entropy Benchmarks"), None),
            ("other", "dataset stub"),
        )
        self.assertEqual(
            classify_articles.classify(paper_row(abstract="", accepted_manuscript_stub=True), None),
            ("other", "accepted-manuscript stub"),
        )
        # If a real arXiv/Crossref abstract is present, accepted_manuscript_stub does not exclude the paper.
        self.assertEqual(
            classify_articles.classify(paper_row(abstract="Real scientific abstract.", accepted_manuscript_stub=True), None)[0],
            "research",
        )
        self.assertEqual(
            classify_articles.classify(paper_row(is_erratum_crossref=True), None),
            ("erratum", "Crossref update-to correction"),
        )
        # @nature.com staff emails & short Nature journal paths (e.g. nature.com/nmat/).
        self.assertTrue(
            classify_articles.is_journal_staff_only(
                [["Nature Materials, . editor.one@nature.com", "Nature Materials https://www.nature.com/nmat/"]],
                "Nature Materials",
            )
        )
        self.assertTrue(
            classify_articles.is_journal_staff_only(
                [["Nature Nanotechnology, . staff.editor@nature.com"]],
                "Nature Nanotechnology",
            )
        )

    def test_write_report_sorts_weak_unreviewed_by_reference_count_desc(self):
        with tempfile.TemporaryDirectory(prefix="qatalogue-classify-") as td:
            orig = classify_articles.REPORT
            classify_articles.REPORT = Path(td) / "report.md"
            try:
                rows = [
                    paper_row(paper_id="W_LOW", venue="Quantum", title="Low ref paper", reference_count=12),
                    paper_row(paper_id="W_NONE", venue="Quantum", title="No ref paper", reference_count=None),
                    paper_row(paper_id="W_HIGH", venue="Quantum Science and Technology", title="High ref review candidate", reference_count=185),
                ]
                results = {r["paper_id"]: ("research", "") for r in rows}
                classify_articles.write_report(rows, results, rows)
                text = classify_articles.REPORT.read_text(encoding="utf-8")
                self.assertIn("(refs: 185)", text)
                self.assertLess(text.index("W_HIGH"), text.index("W_LOW"))
                self.assertLess(text.index("W_LOW"), text.index("W_NONE"))
            finally:
                classify_articles.REPORT = orig

    def test_load_rows_reads_fallback_abstract_retraction_watch_and_staff_affiliations(self):
        _env.fresh_staging()
        retraction_watch_client.load_retraction_watch_rows(
            [
                {"OriginalPaperDOI": "10.1103/physrevx.14.011099", "RetractionNature": "Retraction", "Reason": "Data error"},
                {"OriginalPaperDOI": "10.1103/physrevx.14.011088", "RetractionNature": "Expression of concern", "Reason": "Under review"},
            ],
            source="unit-test",
        )
        with get_staging_connection() as conn:
            conn.executemany(
                "INSERT INTO papers (paper_id, title, year, venue_id, venue_name, doi, total_authors) VALUES (?, ?, 2024, 'V1', ?, ?, ?)",
                [
                    ("W_FB", "Fallback Abstract Paper", "PRX Quantum", "10.1103/prxquantum.5.010301", 2),
                    ("W_RW", "Retracted Via Canonical DOI", "PRX Quantum", "10.5281/zenodo.777", 2),
                    ("W_EOC", "Paper Under Concern", "PRX Quantum", "10.1103/physrevx.14.011088", 2),
                    ("W_STAFF", "Single-photon gatekeepers", "Nature Physics", "10.1038/s41567-024-00009-9", 1),
                ],
            )
            conn.executemany(
                "INSERT INTO paper_text (paper_id, abstract_fallback, canonical_doi) VALUES (?, ?, ?)",
                [
                    ("W_FB", "Real fallback abstract. Physics Subject Headings (PhySH)Quantum computing", None),
                    ("W_RW", "Some abstract.", "10.1103/physrevx.14.011099"),
                    ("W_EOC", "Some abstract.", None),
                ],
            )
            conn.execute("INSERT INTO authors (author_id, name) VALUES ('A1', 'Editor One')")
            conn.execute(
                "INSERT INTO authorships (paper_id, author_id, raw_affiliation_strings) VALUES ('W_STAFF', 'A1', ?)",
                (json.dumps(["Nature Physics https://www.nature.com/naturephysics", "Nature Physics"]),),
            )
            conn.commit()
            rows = {r["paper_id"]: r for r in classify_articles.load_rows(conn)}

        self.assertEqual(rows["W_FB"]["abstract"], "Real fallback abstract.")
        self.assertEqual(classify_articles.classify(rows["W_FB"], None)[0], "research")
        self.assertEqual(classify_articles.classify(rows["W_RW"], None), ("erratum", "Retraction Watch"))
        self.assertEqual(classify_articles.classify(rows["W_RW"], {"kind": "research"})[0], "research")
        self.assertEqual(rows["W_EOC"]["retraction_watch_nature"], "Expression of concern")
        self.assertEqual(classify_articles.classify(rows["W_EOC"], None)[0], "research")
        self.assertTrue(rows["W_STAFF"]["journal_staff_only"])
        self.assertEqual(classify_articles.classify(rows["W_STAFF"], None), ("editorial", "journal-staff affiliation"))

    def test_write_report_handles_empty_rows_without_zero_division(self):
        with tempfile.TemporaryDirectory(prefix="qatalogue-classify-") as td:
            orig = classify_articles.REPORT
            classify_articles.REPORT = Path(td) / "report.md"
            try:
                classify_articles.write_report([], {}, [])
                text = classify_articles.REPORT.read_text()
                self.assertIn("0 papers in staging", text)
            finally:
                classify_articles.REPORT = orig

    def test_extract_nature_type(self):
        self.assertEqual(
            article_types.extract_nature_type({"genre": ["OriginalPaper", "Article"], "contentType": "Article"}),
            ("OriginalPaper", "OriginalPaper ; Article"),
        )
        self.assertEqual(
            article_types.extract_nature_type({"genre": ["ReviewPaper", "Article"], "contentType": "Article"}),
            ("ReviewPaper", "ReviewPaper ; Article"),
        )
        self.assertEqual(
            article_types.extract_nature_type({"genre": ["News", "News & Views"], "contentType": "Article"}),
            ("News & Views", "News ; News & Views"),
        )
        self.assertEqual(
            article_types.extract_nature_type({"genre": ["Article"], "contentType": "Article"}),
            ("Article", "Article"),
        )
        self.assertEqual(
            article_types.extract_nature_type({"genre": "ReviewPaper", "contentType": "Article"}),
            ("ReviewPaper", "Article"),
        )
        self.assertEqual(
            article_types.extract_nature_type({"contentType": "Article"}),
            ("Article", "Article"),
        )
        self.assertEqual(article_types.extract_nature_type({}), (None, None))

    def test_run_nature_skips_without_key_and_saves_meta_api_batches(self):
        _env.fresh_staging()
        conn = get_staging_connection()
        self.addCleanup(conn.close)
        conn.executemany(
            "INSERT INTO papers (paper_id, doi) VALUES (?, ?)",
            [
                ("W1", "10.1038/s41567-024-00001-1"),
                ("W2", "10.1038/s41534-024-00002-2"),
                ("W3", "10.1038/s41467-024-00003-3"),
            ],
        )
        article_types.ensure_table(conn)

        article_types.run_nature(conn, refresh=False, limit=None, api_key="")
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM paper_publisher_types").fetchone()[0], 0)

        responses = [
            (
                200,
                json.dumps({
                    "records": [
                        {"doi": "10.1038/s41567-024-00001-1", "genre": ["OriginalPaper", "Article"], "contentType": "Article"},
                        {"doi": "10.1038/s41534-024-00002-2", "genre": ["News", "News & Views"], "contentType": "Article"},
                    ],
                }).encode("utf-8"),
            ),
            (429, b""),
        ]
        seen = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                seen.append(self.path)
                status, body = responses[min(len(seen) - 1, len(responses) - 1)]
                self.send_response(status)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(lambda: (httpd.shutdown(), httpd.server_close()))
        threading.Thread(target=httpd.serve_forever, daemon=True).start()

        orig_url = article_types.SPRINGER_API_URL
        orig_batch = article_types.NATURE_BATCH
        orig_delay = article_types.NATURE_DELAY
        orig_req = article_types.request
        article_types.SPRINGER_API_URL = f"http://127.0.0.1:{httpd.server_port}/meta/v2/json"
        article_types.NATURE_BATCH = 2
        article_types.NATURE_DELAY = 0
        article_types.request = lambda *a, **k: orig_req(*a, **{**k, "backoff": lambda _: 0})
        try:
            article_types.run_nature(conn, refresh=False, limit=None, api_key="test-key")
        finally:
            article_types.SPRINGER_API_URL = orig_url
            article_types.NATURE_BATCH = orig_batch
            article_types.NATURE_DELAY = orig_delay
            article_types.request = orig_req

        rows = {
            r[0]: r[1:]
            for r in conn.execute("SELECT paper_id, source, publisher_type, detail, status FROM paper_publisher_types")
        }
        self.assertEqual(rows["W1"], ("nature", "OriginalPaper", "OriginalPaper ; Article", "ok"))
        self.assertEqual(rows["W2"], ("nature", "News & Views", "News ; News & Views", "ok"))
        # HTTP 429 stops cleanly instead of marking W3 unavailable.
        self.assertNotIn("W3", rows)
        self.assertGreaterEqual(len(seen), 2)
        self.assertIn("api_key=test-key", seen[0])

    def test_generic_journal_article_does_not_short_circuit_and_raw_html_titles_are_cleaned(self):
        # PubMed / EuropePMC generic "Journal Article" and APS generic "article" must not hide reviews/errata/news.
        self.assertEqual(
            classify_articles.classify(
                paper_row(
                    psource="pubmed",
                    ptype="Journal Article",
                    pstatus="ok",
                    title="Mutually Unbiased Bases in Composite Dimensions &ndash; A Review",
                ),
                None,
            )[0],
            "review",
        )
        self.assertEqual(
            classify_articles.classify(
                paper_row(
                    psource="europepmc",
                    ptype="Journal Article",
                    pstatus="ok",
                    work_type="editorial",
                ),
                None,
            )[0],
            "editorial",
        )
        self.assertEqual(
            classify_articles.classify(
                paper_row(
                    psource="aps",
                    ptype="article",
                    pstatus="ok",
                    doi="10.1103/physrevlett.118.009901",
                ),
                None,
            )[0],
            "erratum",
        )
        # Clean research paper with generic PubMed "Journal Article" still ends up research.
        self.assertEqual(
            classify_articles.classify(
                paper_row(psource="pubmed", ptype="Journal Article", pstatus="ok"),
                None,
            ),
            ("research", "publisher (pubmed): Journal Article"),
        )
        # HTML-encoded entity dash in title is decoded cleanly by clean_title() before regex checks.
        self.assertEqual(
            classify_articles.classify(
                paper_row(title="Quantum Metrology &#8211; A Review"),
                None,
            )[0],
            "review",
        )
        # Reinstated Retraction Watch paper is not excluded as erratum.
        self.assertEqual(
            classify_articles.classify(
                paper_row(retraction_watch_nature="Reinstatement"),
                None,
            )[0],
            "research",
        )

    def test_expanded_venues_classification_and_article_type_routing(self):
        # Conference front-matter / session-chair stubs (e.g. ASPLOS Session details).
        self.assertEqual(
            classify_articles.classify(
                paper_row(venue="ASPLOS", doi="10.1145/3297858.3304000", title="Session details: Quantum Computing"),
                None,
            ),
            ("editorial", "title: conference front matter"),
        )
        self.assertEqual(
            classify_articles.classify(
                paper_row(venue="STOC", doi="10.1145/3564246.3585000", title="Message from the Program Chairs"),
                None,
            )[0],
            "editorial",
        )
        # Research paper mentioning "session" inside the title stays research.
        self.assertEqual(
            classify_articles.classify(
                paper_row(venue="ASPLOS", doi="10.1145/3297858.3304001", title="Cross-session calibration of superconducting qubits"),
                None,
            )[0],
            "research",
        )
        # PNAS "Correction for ..." title pattern.
        self.assertEqual(
            classify_articles.classify(
                paper_row(venue="PNAS", doi="10.1073/pnas.2400001121", title="Correction for Smith et al., Quantum coherence"),
                None,
            )[0],
            "erratum",
        )
        # Communications Physics (10.1038/s42*) & legacy Light: Science & Applications (10.1038/lsa*) 1-author no-abstract items.
        self.assertEqual(
            classify_articles.classify(
                paper_row(venue="Communications Physics", doi="10.1038/s42005-024-00001-1", authors=1, abstract=""),
                None,
            )[0],
            "perspective",
        )
        self.assertEqual(
            classify_articles.classify(
                paper_row(venue="Light: Science & Applications", doi="10.1038/lsa.2017.10", authors=1, abstract=""),
                None,
            )[0],
            "perspective",
        )
        # APS Harvest API casing & CC-BY OA routing for Physical Review Research and Physical Review E.
        self.assertEqual(article_types.aps_doi("10.1103/physrevresearch.5.013001"), "10.1103/PhysRevResearch.5.013001")
        self.assertEqual(article_types.aps_doi("10.1103/physreve.105.014101"), "10.1103/PhysRevE.105.014101")
        self.assertIn("S4210240247", article_types.APS_OPEN_VENUES)
        self.assertIn("10.1103/physrevresearch.", article_types.APS_OPEN)

        # Europe PMC and PubMed queries include PNAS (10.1073/*) even without an OpenAlex PMID.
        _env.fresh_staging()
        conn = get_staging_connection()
        self.addCleanup(conn.close)
        conn.execute("INSERT INTO papers (paper_id, doi, venue_id, year, title) VALUES ('W_PNAS', '10.1073/pnas.2400001121', 'S125754415', 2024, 'Quantum simulation')")
        conn.execute("INSERT INTO papers (paper_id, doi, venue_id, year, title) VALUES ('W_PRR', '10.1103/physrevresearch.6.013001', 'S4210240247', 2024, 'Quantum circuits')")
        article_types.ensure_table(conn)
        aps_open_ids = [pid for pid, _ in article_types.todo_for_aps(conn, "open", refresh=False, limit=None)]
        self.assertEqual(aps_open_ids, ["W_PRR"])

        seen_epmc = []
        class _FakeEpmc:
            def fetch_by_doi_result(self, doi, *, bypass_cache=False):
                seen_epmc.append(doi)
                return FetchResult("not_found", None)
        article_types.run_europepmc(conn, refresh=False, limit=None, client=_FakeEpmc())
        self.assertEqual(seen_epmc, ["10.1073/pnas.2400001121"])

        seen_pm = []
        class _FakePm:
            def fetch_batch_records_by_dois_result(self, dois, *, bypass_cache=False):
                seen_pm.extend(dois)
                return {}, set()
        article_types.run_pubmed(conn, refresh=False, limit=None, client=_FakePm())
        self.assertEqual(seen_pm, ["10.1073/pnas.2400001121"])

    def test_canonical_doi_triggers_doi_classification_patterns(self):
        self.assertEqual(
            classify_articles.classify(
                paper_row(doi="10.48550/arxiv.2401.00001", canonical_doi="10.1103/physrevlett.120.019901"),
                None,
            ),
            ("erratum", "DOI: APS erratum"),
        )
        self.assertEqual(
            classify_articles.classify(
                paper_row(doi="", canonical_doi="10.1038/d41586-024-00001-1"),
                None,
            ),
            ("news", "DOI: Nature news"),
        )


if __name__ == "__main__":
    unittest.main()
