import tests  # noqa: F401  isort: skip

import asyncio
import unittest
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import mongomock

from app.services import tmdb_credits

CREDITS = {
    "cast": [
        {"id": 1564419, "name": "Nanoka Hara"},
        {"id": 149894, "name": "Yūki Kaji"},
        {"id": 5, "name": "Same Name"},
        {"id": 6, "name": "Same Name"},
    ],
    "crew": [{"id": 77, "name": "Makoto Shinkai"}],
}


def meta():
    return {"app_extras": {
        "cast": [
            {"name": "Nanoka Hara", "character": "Suzume"},
            {"name": "Kaji Yuki"},
            {"name": "Same Name"},
            {"name": "Unknown Person"},
        ],
        "directors": [{"name": "Makoto Shinkai"}],
    }}


def database():
    db = mongomock.MongoClient().db
    db.fribb_mappings.insert_one({"kitsu_id": 46000, "tmdb_movie_id": "916224", "tmdb_tv_id": None})
    db.fribb_mappings.insert_one({"kitsu_id": 7442, "tmdb_movie_id": None, "tmdb_tv_id": "1429"})
    return db


def response(status=200, payload=None):
    result = MagicMock(status_code=status)
    result.json.return_value = payload or {}
    return result


async def add_person_ids(meta, kitsu_id, is_movie, wait):
    extras = meta.get("app_extras")
    if not tmdb_credits.has_credentials() or not isinstance(extras, dict) or not any(extras.get(f) for f in tmdb_credits.PEOPLE_FIELDS):
        return True
    people, ok = await tmdb_credits.fetch_person_ids(kitsu_id, is_movie, wait)
    if people:
        tmdb_credits.apply_person_ids(meta, people)
    return ok


class TmdbCreditsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = database()
        patches = [
            patch.object(tmdb_credits, "db", self.db),
            patch.object(tmdb_credits.Config, "TMDB_READ_TOKEN", "token"),
        ]
        for item in patches:
            item.start()
            self.addCleanup(item.stop)
        tmdb_credits._inflight.clear()

    def test_name_key_ignores_case_accents_and_order(self):
        self.assertEqual(tmdb_credits.name_key("Yūki Kaji"), tmdb_credits.name_key("KAJI Yuki"))
        self.assertEqual(tmdb_credits.name_key("Yuuki Kaji"), tmdb_credits.name_key("Yūki Kaji"))
        self.assertEqual(tmdb_credits.name_key("Kouki Uchiyama"), tmdb_credits.name_key("Kōki Uchiyama"))
        self.assertEqual(tmdb_credits.name_key(None), "")

    async def test_matching_names_get_ids_and_shared_names_do_not(self):
        client = MagicMock(get=AsyncMock(return_value=response(payload=CREDITS)))
        result = meta()
        with patch.object(tmdb_credits, "get_client", return_value=client):
            self.assertTrue(await add_person_ids(result, "46000", True, 2))
        cast = result["app_extras"]["cast"]
        self.assertEqual([person.get("tmdbId") for person in cast], [1564419, 149894, None, None])
        self.assertEqual(result["app_extras"]["directors"][0]["tmdbId"], 77)
        self.assertIn("/movie/916224/credits", client.get.await_args.args[0])

    async def test_series_use_aggregate_credits_and_the_cache(self):
        client = MagicMock(get=AsyncMock(return_value=response(payload=CREDITS)))
        with patch.object(tmdb_credits, "get_client", return_value=client):
            await add_person_ids(meta(), 7442, False, 2)
            second = meta()
            await add_person_ids(second, 7442, False, 2)
        self.assertEqual(client.get.await_count, 1)
        self.assertIn("/tv/1429/aggregate_credits", client.get.await_args.args[0])
        self.assertEqual(second["app_extras"]["cast"][0]["tmdbId"], 1564419)

    async def test_missing_show_is_cached_as_empty(self):
        client = MagicMock(get=AsyncMock(return_value=response(404)))
        result = meta()
        with patch.object(tmdb_credits, "get_client", return_value=client):
            self.assertTrue(await add_person_ids(result, "46000", True, 2))
        self.assertNotIn("tmdbId", result["app_extras"]["cast"][0])
        doc = self.db[tmdb_credits.CACHE].find_one({"_id": "movie:916224"})
        self.assertEqual(doc["people"], {})

    async def test_slow_tmdb_reports_partial_and_still_fills_the_cache(self):
        async def slow(*_args, **_kwargs):
            await asyncio.sleep(0.05)
            return response(payload=CREDITS)

        client = MagicMock(get=AsyncMock(side_effect=slow))
        result = meta()
        with patch.object(tmdb_credits, "get_client", return_value=client):
            self.assertFalse(await add_person_ids(result, "46000", True, 0.001))
            await asyncio.sleep(0.1)
        self.assertNotIn("tmdbId", result["app_extras"]["cast"][0])
        self.assertEqual(self.db[tmdb_credits.CACHE].find_one({"_id": "movie:916224"})["people"]["hara nanoka"], 1564419)

    async def test_no_key_no_mapping_or_no_people_change_nothing(self):
        client = MagicMock(get=AsyncMock())
        with patch.object(tmdb_credits, "get_client", return_value=client):
            self.assertTrue(await add_person_ids(meta(), "999", False, 2))
            self.assertTrue(await add_person_ids({"name": "x"}, "46000", True, 2))
            with patch.object(tmdb_credits.Config, "TMDB_READ_TOKEN", ""), \
                    patch.object(tmdb_credits.Config, "TMDB_API_KEY", ""):
                self.assertTrue(await add_person_ids(meta(), "46000", True, 2))
        client.get.assert_not_awaited()

    async def test_expired_cache_is_refetched(self):
        self.db[tmdb_credits.CACHE].insert_one({
            "_id": "movie:916224", "people": {}, "expires_at": datetime.now(UTC) - timedelta(days=1),
        })
        client = MagicMock(get=AsyncMock(return_value=response(payload=CREDITS)))
        result = meta()
        with patch.object(tmdb_credits, "get_client", return_value=client):
            await add_person_ids(result, "46000", True, 2)
        self.assertEqual(result["app_extras"]["cast"][0]["tmdbId"], 1564419)


class TestTmdbCreditsCache(unittest.IsolatedAsyncioTestCase):
    async def test_transient_error_returns_degraded_false(self):
        meta = {"app_extras": {"cast": [{"name": "Yuki Kaji"}]}}
        with (
            patch.object(tmdb_credits, "has_credentials", return_value=True),
            patch.object(tmdb_credits, "tmdb_ref", return_value="tv:1429"),
            patch.object(tmdb_credits, "_cached", return_value=None),
            patch.object(tmdb_credits, "_fetch", AsyncMock(side_effect=RuntimeError("503"))),
        ):
            ok = await add_person_ids(meta, "7442", False, 1.0)
        self.assertFalse(ok)


class TestTmdbPersonSearchFallback(unittest.IsolatedAsyncioTestCase):
    def _mock_http(self, payloads: dict):
        calls = []

        async def fake_get(url, headers=None, params=None, timeout=10):
            query = (params or {}).get("query", "")
            calls.append(query)
            resp = MagicMock()
            resp.status_code = 200
            resp.json.return_value = {"results": payloads.get(query, [])}
            resp.raise_for_status = MagicMock()
            return resp

        client = MagicMock()
        client.get = fake_get
        return client, calls

    async def test_single_match_ambiguity_mismatch_cache_and_cap(self):
        client_db = mongomock.MongoClient()
        db = client_db["anisync_test"]
        tmdb_credits._search_inflight.clear()

        payloads = {
            "Hiroki Yasumoto": [{"id": 124653, "name": "Hiroki Yasumoto", "known_for_department": "Acting", "known_for": []}],
            "Same Dept": [
                {"id": 11, "name": "Same Dept", "known_for_department": "Acting", "known_for": [{"genre_ids": [18], "original_language": "en"}]},
                {"id": 12, "name": "Same Dept", "known_for_department": "Acting", "known_for": [{"genre_ids": [16], "original_language": "ja"}]},
            ],
            "True Ambiguous": [
                {"id": 21, "name": "True Ambiguous", "known_for_department": "Acting", "known_for": [{"genre_ids": [16], "original_language": "ja"}]},
                {"id": 22, "name": "True Ambiguous", "known_for_department": "Acting", "known_for": [{"genre_ids": [16], "original_language": "ja"}]},
            ],
            "Wrong Name": [{"id": 31, "name": "Someone Else", "known_for_department": "Acting", "known_for": []}],
            "Mixed Dept": [
                {"id": 41, "name": "Mixed Dept", "known_for_department": "Acting", "known_for": []},
                {"id": 42, "name": "Mixed Dept", "known_for_department": "Directing", "known_for": []},
            ],
        }
        http_client, calls = self._mock_http(payloads)

        meta = {
            "app_extras": {
                "cast": [
                    {"name": "Already Set", "tmdbId": 999},
                    {"name": "Hiroki Yasumoto"},
                    {"name": "Same Dept"},
                    {"name": "True Ambiguous"},
                    {"name": "Wrong Name"},
                ],
                "directors": [
                    {"name": "Mixed Dept"},
                ],
            }
        }

        with (
            patch.object(tmdb_credits, "db", db),
            patch.object(tmdb_credits, "has_credentials", return_value=True),
            patch.object(tmdb_credits, "get_client", return_value=http_client),
        ):
            ok = await tmdb_credits.resolve_missing_person_ids(meta, 2.0)

        self.assertTrue(ok)
        self.assertEqual(meta["app_extras"]["cast"][0]["tmdbId"], 999)
        self.assertEqual(meta["app_extras"]["cast"][1]["tmdbId"], 124653)
        self.assertEqual(meta["app_extras"]["cast"][2]["tmdbId"], 12)
        self.assertNotIn("tmdbId", meta["app_extras"]["cast"][3])
        self.assertNotIn("tmdbId", meta["app_extras"]["cast"][4])
        self.assertEqual(meta["app_extras"]["directors"][0]["tmdbId"], 42)
        self.assertEqual(len(calls), 5)

        # Second call hits cache cleanly with 0 HTTP calls
        calls.clear()
        meta2 = {"app_extras": {"cast": [{"name": "Hiroki Yasumoto"}]}}
        with (
            patch.object(tmdb_credits, "db", db),
            patch.object(tmdb_credits, "has_credentials", return_value=True),
            patch.object(tmdb_credits, "get_client", return_value=http_client),
        ):
            ok2 = await tmdb_credits.resolve_missing_person_ids(meta2, 2.0)
        self.assertTrue(ok2)
        self.assertEqual(calls, [])
        self.assertEqual(meta2["app_extras"]["cast"][0]["tmdbId"], 124653)

        # Cap at 6 uncached searches
        cap_payloads = {f"Actor {i}": [{"id": 500 + i, "name": f"Actor {i}", "known_for_department": "Acting"}] for i in range(9)}
        cap_client, cap_calls = self._mock_http(cap_payloads)
        meta_cap = {"app_extras": {"cast": [{"name": f"Actor {i}"} for i in range(9)]}}
        with (
            patch.object(tmdb_credits, "db", db),
            patch.object(tmdb_credits, "has_credentials", return_value=True),
            patch.object(tmdb_credits, "get_client", return_value=cap_client),
        ):
            await tmdb_credits.resolve_missing_person_ids(meta_cap, 2.0)
        self.assertEqual(len(cap_calls), 6)
        filled = [c for c in meta_cap["app_extras"]["cast"] if "tmdbId" in c]
        self.assertEqual(len(filled), 6)
