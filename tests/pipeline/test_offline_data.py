"""make offline-data: each reference source in reference.db is downloaded again only when it is out of date."""
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

import _env

_env.init()
from pipeline.clients import arxiv_oai_client, retraction_watch_client, ror_client
from pipeline.clients.http_retry import RetriesExhausted
from pipeline.db import connection as db_conn

ORG = {
    "id": "https://ror.org/0fake0001",
    "status": "active",
    "names": [{"value": "Example Quantum Institute", "types": ["ror_display"]}],
    "locations": [{"geonames_details": {"country_code": "XA", "name": "Exampletown"}}],
}


def iso(dt: datetime) -> str:
    return dt.isoformat(timespec="seconds")


class RorDump(unittest.TestCase):
    def setUp(self):
        _env.fresh_cache()

    def test_the_indexed_version_is_kept(self):
        ror_client.load_ror_dump_records([ORG], source="test", version="v9.1")
        with mock.patch.object(ror_client, "latest_ror_release", return_value=("v9.1", "https://example.org/x.zip", "x.zip")), \
                mock.patch.object(ror_client, "request") as http:
            count, version, downloaded = ror_client.download_latest_ror_dump()
        http.assert_not_called()
        self.assertEqual((count, version, downloaded), (1, "v9.1", False))

    def test_a_failed_version_check_keeps_an_indexed_dump_and_fails_without_one(self):
        down = RetriesExhausted("down", status=503)
        with mock.patch.object(ror_client, "latest_ror_release", side_effect=down):
            with self.assertRaises(RetriesExhausted):
                ror_client.download_latest_ror_dump()
        ror_client.load_ror_dump_records([ORG], source="test", version="v9.1")
        with mock.patch.object(ror_client, "latest_ror_release", side_effect=down):
            self.assertEqual(ror_client.download_latest_ror_dump(), (1, "v9.1", False))

    def test_a_new_dump_drops_the_cached_api_profiles_it_holds(self):
        from pipeline.clients import cache_store
        cache_store.set_cached("https://api.ror.org/v2/organizations/0fake0001", ORG, table="ror_api_cache")
        cache_store.set_cached("https://api.ror.org/v2/organizations/0other002", {"id": "x"}, table="ror_api_cache")
        ror_client.load_ror_dump_records([ORG], source="test", version="v9.2")
        self.assertEqual(cache_store.drop_superseded_ror_profiles(), 1)
        self.assertEqual(cache_store.get_cached("https://api.ror.org/v2/organizations/0fake0001", table="ror_api_cache"),
                         (False, None))
        self.assertTrue(cache_store.get_cached("https://api.ror.org/v2/organizations/0other002", table="ror_api_cache")[0])


class RetractionWatch(unittest.TestCase):
    def setUp(self):
        _env.fresh_cache()

    def index(self, loaded_at: datetime):
        retraction_watch_client.load_retraction_watch_rows(
            [{"OriginalPaperDOI": "10.1/x", "RetractionNature": "Retraction"}], source="test")
        with db_conn.open_reference() as conn:
            conn.execute("UPDATE retraction_watch_meta SET value = ? WHERE key = 'loaded_at'", (iso(loaded_at),))

    def test_a_copy_younger_than_the_limit_is_kept_and_an_older_one_replaced(self):
        now = datetime.now(timezone.utc)
        self.index(now - timedelta(days=2))
        with mock.patch.object(retraction_watch_client, "request") as http:
            self.assertIsNone(retraction_watch_client.download_retraction_watch(max_age_days=7))
        http.assert_not_called()
        self.index(now - timedelta(days=9))
        csv = b"OriginalPaperDOI,RetractionNature\n10.1/y,Retraction\n10.1/z,Correction\n"
        with mock.patch.object(retraction_watch_client, "request", return_value=csv) as http:
            self.assertEqual(retraction_watch_client.download_retraction_watch(max_age_days=7), 2)
        http.assert_called_once()

    def test_a_failed_download_keeps_the_indexed_copy(self):
        self.index(datetime.now(timezone.utc) - timedelta(days=30))
        with mock.patch.object(retraction_watch_client, "request", side_effect=RetriesExhausted("down", status=503)):
            self.assertIsNone(retraction_watch_client.download_retraction_watch(max_age_days=7))
        self.assertTrue(retraction_watch_client.has_retraction_watch())


class ArxivIndex(unittest.TestCase):
    def setUp(self):
        _env.fresh_cache()

    def harvested(self, sets, loaded_at: datetime):
        with db_conn.open_reference() as conn:
            db_conn.ensure_arxiv_tables(conn)
            conn.executemany("INSERT OR REPLACE INTO arxiv_dump_meta (key, value) VALUES (?, ?)",
                             [("sets", ",".join(sets)), ("loaded_at", iso(loaded_at)), ("status", "ok")])

    def test_a_recent_harvest_is_kept_and_an_older_one_continued_from_a_day_before_it(self):
        loaded = datetime.now(timezone.utc) - timedelta(hours=3)
        self.harvested(arxiv_oai_client.DEFAULT_SETS, loaded)
        with mock.patch.object(arxiv_oai_client, "harvest_sets") as harvest:
            self.assertEqual(arxiv_oai_client.refresh_index(), 0)
        harvest.assert_not_called()
        loaded = datetime(2026, 3, 10, 12, 0, tzinfo=timezone.utc)
        self.harvested(arxiv_oai_client.DEFAULT_SETS, loaded)
        with mock.patch.object(arxiv_oai_client, "harvest_sets", return_value=5) as harvest:
            self.assertEqual(arxiv_oai_client.refresh_index(), 5)
        self.assertEqual(harvest.call_args.kwargs["from_date"], "2026-03-09")

    def test_sets_never_harvested_in_full_are_harvested_from_the_start(self):
        self.harvested(["physics:quant-ph"], datetime(2026, 3, 10, tzinfo=timezone.utc))
        with mock.patch.object(arxiv_oai_client, "harvest_sets", return_value=7) as harvest:
            arxiv_oai_client.refresh_index(arxiv_oai_client.PHYSICS_SETS)
        self.assertIsNone(harvest.call_args.kwargs["from_date"])

    def test_a_failed_update_keeps_a_complete_index(self):
        self.harvested(arxiv_oai_client.DEFAULT_SETS, datetime(2026, 3, 10, tzinfo=timezone.utc))
        with mock.patch.object(arxiv_oai_client, "harvest_sets", side_effect=RuntimeError("arXiv OAI-PMH harvest incomplete")):
            self.assertEqual(arxiv_oai_client.refresh_index(), 0)

    def test_a_harvest_that_stops_early_does_not_count_as_covering_its_sets(self):
        loaded = datetime(2026, 3, 10, tzinfo=timezone.utc)
        self.harvested(["physics:quant-ph"], loaded)
        down = RetriesExhausted("down", status=503)
        with mock.patch.object(arxiv_oai_client, "request", side_effect=down):
            arxiv_oai_client.harvest_sets(arxiv_oai_client.PHYSICS_SETS, delay=0)
        info = arxiv_oai_client.arxiv_dump_info()
        self.assertEqual((info["status"], info["sets"], info["loaded_at"]), ("partial", "physics:quant-ph", iso(loaded)))
        with mock.patch.object(arxiv_oai_client, "harvest_sets", return_value=0) as harvest:
            arxiv_oai_client.refresh_index(arxiv_oai_client.PHYSICS_SETS)
        self.assertIsNone(harvest.call_args.kwargs["from_date"])

    def test_a_harvest_capped_by_max_pages_is_not_marked_complete(self):
        with mock.patch.object(arxiv_oai_client, "request", return_value=([], "next-page")) as http:
            arxiv_oai_client.harvest_sets(["physics:quant-ph"], max_pages=1, delay=0)
        self.assertEqual(http.call_count, 1)
        info = arxiv_oai_client.arxiv_dump_info()
        self.assertEqual(info["status"], "partial")
        self.assertNotIn("loaded_at", info)
        self.assertNotIn("sets", info)


if __name__ == "__main__":
    unittest.main()
