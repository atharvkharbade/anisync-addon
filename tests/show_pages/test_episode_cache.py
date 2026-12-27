import tests  # noqa: F401  isort: skip

import datetime
import unittest
from datetime import UTC, timedelta
from datetime import datetime as DateTime
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import mongomock

from app.services import watched_titles


class AniZipLate404Test(unittest.IsolatedAsyncioTestCase):
    async def test_late_404_does_not_replace_positive_alias_record(self):
        from app.routes.meta import fetchers

        db = mongomock.MongoClient().db
        col = db.anizp_meta_cache
        positive = {"episodes": {"1": {"airdate": "2020-01-01"}}, "mappings": {"mal_id": 50, "anilist_id": 7}}

        class _Client:
            async def get(self, url, params=None, timeout=None):
                # While this request waited, another request wrote the alias key.
                col.update_one(
                    {"key": "mal_50"},
                    {"$set": {"key": "mal_50", "data": positive, "expires_at": datetime.datetime(2099, 1, 1)}},
                    upsert=True,
                )
                return httpx.Response(404, request=httpx.Request("GET", url))

        with patch("app.services.db.db", db), patch.object(fetchers, "get_client", return_value=_Client()):
            result = await fetchers.fetch_anizp_metadata(mal_id="50")

        self.assertEqual(result, positive)
        doc = col.find_one({"key": "mal_50"})
        self.assertEqual(doc["data"], positive)
        self.assertNotIn("is_miss", doc)

    async def test_positive_write_between_reread_and_miss_write_wins(self):
        from app.routes.meta import fetchers

        db = mongomock.MongoClient().db
        col = db.anizp_meta_cache
        col.create_index("key", unique=True)
        positive = {"episodes": {"1": {"airdate": "2020-01-01"}}, "mappings": {"mal_id": 52}}
        real_find_one = col.find_one
        state = {"reads": 0}

        def _find_one(query, *a, **k):
            result = real_find_one(query, *a, **k)
            state["reads"] += 1
            if state["reads"] == 2:
                # The re-read just saw no document; a positive write lands right after it.
                col.insert_one({"key": "mal_52", "data": positive, "expires_at": datetime.datetime(2099, 1, 1)})
            return result

        class _Client:
            async def get(self, url, params=None, timeout=None):
                return httpx.Response(404, request=httpx.Request("GET", url))

        with (
            patch("app.services.db.db", db),
            patch.object(col, "find_one", side_effect=_find_one),
            patch.object(db, "get_collection", return_value=col),
            patch.object(fetchers, "get_client", return_value=_Client()),
        ):
            result = await fetchers.fetch_anizp_metadata(mal_id="52")

        self.assertEqual(result, positive)
        doc = real_find_one({"key": "mal_52"})
        self.assertEqual(doc["data"], positive)
        self.assertNotIn("is_miss", doc)

    async def test_expired_nonpositive_record_without_miss_flag_gets_a_miss(self):
        from app.routes.meta import fetchers

        db = mongomock.MongoClient().db
        old = datetime.datetime(2020, 1, 1)
        db.anizp_meta_cache.insert_one({"key": "mal_53", "data": {}, "expires_at": old, "updated_at": old})
        hits = []

        class _Client:
            async def get(self, url, params=None, timeout=None):
                hits.append(url)
                return httpx.Response(404, request=httpx.Request("GET", url))

        with patch("app.services.db.db", db), patch.object(fetchers, "get_client", return_value=_Client()):
            await fetchers.fetch_anizp_metadata(mal_id="53")
            await fetchers.fetch_anizp_metadata(mal_id="53")
        self.assertEqual(len(hits), 1)
        self.assertTrue(db.anizp_meta_cache.find_one({"key": "mal_53"})["is_miss"])

    async def test_plain_404_still_writes_a_miss(self):
        from app.routes.meta import fetchers

        db = mongomock.MongoClient().db

        class _Client:
            async def get(self, url, params=None, timeout=None):
                return httpx.Response(404, request=httpx.Request("GET", url))

        with patch("app.services.db.db", db), patch.object(fetchers, "get_client", return_value=_Client()):
            self.assertEqual(await fetchers.fetch_anizp_metadata(mal_id="51"), {})
        self.assertTrue(db.anizp_meta_cache.find_one({"key": "mal_51"})["is_miss"])


class WarmMetadataTests(unittest.IsolatedAsyncioTestCase):
    async def test_fetches_missing_and_purged_only_up_to_limit(self):
        now = DateTime.now(UTC)
        rows = [
            {"kitsu_id": "1", "progress": 3}, {"kitsu_id": "2", "progress": 1},
            {"kitsu_id": "3", "tracker_completed": True}, {"kitsu_id": "4", "progress": 2},
            {"kitsu_id": "5", "progress": 0}, {"kitsu_id": "6", "progress": 4, "playback_only": True},
        ]
        cache = MagicMock()
        cache.find.return_value = [
            {"kitsu_id": "1", "expires_at": now + timedelta(days=1)},
            {"kitsu_id": "2", "expires_at": now - timedelta(days=40)},
        ]
        fetch = AsyncMock(return_value={})
        with (
            patch.object(watched_titles.db, "kitsu_meta_cache", cache),
            patch("app.routes.meta.fetchers.fetch_kitsu_meta", fetch),
        ):
            remaining = await watched_titles.warm_metadata({"hide_nsfw": True}, rows, limit=2)
        self.assertEqual(remaining, 1)
        self.assertEqual(sorted(call.args[0] for call in fetch.await_args_list), ["2", "3"])
        self.assertTrue(all(call.kwargs == {"allow_nsfw": False} for call in fetch.await_args_list))

    async def test_fetch_errors_do_not_raise(self):
        cache = MagicMock()
        cache.find.return_value = []
        with (
            patch.object(watched_titles.db, "kitsu_meta_cache", cache),
            patch("app.routes.meta.fetchers.fetch_kitsu_meta", AsyncMock(side_effect=RuntimeError)),
        ):
            self.assertEqual(await watched_titles.warm_metadata({}, [{"kitsu_id": "9", "progress": 1}]), 0)
