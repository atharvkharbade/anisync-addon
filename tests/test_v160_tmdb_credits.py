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


if __name__ == "__main__":
    unittest.main()
