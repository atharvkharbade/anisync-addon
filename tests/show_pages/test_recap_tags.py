import tests  # noqa: F401  isort: skip

import unittest
from unittest.mock import AsyncMock, patch

import mongomock

from app.factory import create_app
from app.routes.catalog.formatting import background_fetch_and_cache_filler
from app.routes.meta.stremio import map_kitsu_to_stremio
from app.services.db import get_jikan_episode_flags, get_jikan_filler_cache, set_jikan_filler_cache

KITSU = {"data": {"id": "42", "attributes": {"canonicalTitle": "Example", "subtype": "tv", "episodeCount": 1}}}


class TestRecapTags(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch("app.services.db.media.jikan_cache_collection", mongomock.MongoClient().test.episodes))

    async def test_worker_backfills_old_docs_and_keeps_filler_for_an_omitted_episode(self):
        set_jikan_filler_cache("7", 1, True)
        set_jikan_filler_cache("7", 3, True)
        self.assertEqual(get_jikan_episode_flags("7", 1), {"filler": True, "recap": None})
        page = [{"mal_id": 1, "filler": True, "recap": True}, {"mal_id": 2, "filler": False, "recap": True}]
        with (
            patch("app.routes.catalog.formatting.asyncio.sleep", new_callable=AsyncMock),
            patch("app.api.jikan.get_anime_episodes", side_effect=[page, page, page]) as fetch,
        ):
            for episode in (1, 2, 3, 4):
                await background_fetch_and_cache_filler("7", episode)
            self.assertEqual(fetch.await_count, 3)
        self.assertEqual(get_jikan_episode_flags("7", 1), {"filler": True, "recap": True})
        self.assertEqual(get_jikan_episode_flags("7", 2), {"filler": False, "recap": True})
        self.assertEqual(get_jikan_episode_flags("7", 3), {"filler": True, "recap": False})
        self.assertEqual(get_jikan_episode_flags("7", 4), {"filler": False, "recap": False})
        self.assertTrue(get_jikan_filler_cache("7", 3))

    def test_episode_prefixes_and_pending_flags(self):
        for recap in (None, False, True):
            for filler in (False, True):
                for show_recap in (False, True):
                    for show_filler in (False, True):
                        with self.subTest(recap=recap, filler=filler, show_recap=show_recap, show_filler=show_filler):
                            flags = {"recap": recap, "filler": filler}
                            pending = set()
                            with patch("app.services.db.get_jikan_episode_flags", return_value=flags) as read:
                                meta = map_kitsu_to_stremio(
                                    KITSU, "kitsu:42", mal_id="7", show_filler_tags=show_filler,
                                    show_recap_tags=show_recap, pending_episode_flags=pending,
                                )
                            prefix = ""
                            if show_recap and recap:
                                prefix = "[Recap] "
                            elif not (show_recap and recap is None) and show_filler and filler:
                                prefix = "[Filler] "
                            self.assertEqual(meta["videos"][0]["title"], prefix + "Episode 1")
                            self.assertEqual(pending, {1} if show_recap and recap is None else set())
                            self.assertEqual(read.call_count, int(show_recap or show_filler))

    async def test_route_pending_flags_get_short_cache(self):
        app = create_app()
        with (
            patch("app.routes.meta.is_valid_user_id", return_value=True),
            patch("app.routes.install_access.lookup_user_key", return_value=({"uid": "recap", "show_recap_tags": True}, "token")),
            patch("app.routes.meta.fetch_kitsu_meta", new_callable=AsyncMock, return_value=KITSU),
            patch("app.routes.meta.resolve", new_callable=AsyncMock, return_value=("7", None)),
            patch("app.routes.meta.fetch_anizp_metadata", new_callable=AsyncMock, return_value={}),
            patch("app.routes.meta.resolve_external_ids", return_value=(None, None, None, False)),
            patch("app.routes.meta.fetch_provider_overrides", new_callable=AsyncMock, return_value=(None, None)),
            patch("app.routes.meta.get_show_details", new_callable=AsyncMock, return_value={}),
            patch("app.services.db.get_user_anime_meta_status", return_value=None),
            patch("app.routes.catalog.background_fetch_and_cache_filler", new_callable=AsyncMock) as fetch,
            patch("app.routes.catalog.currently_fetching_pairs", set()),
        ):
            client = app.test_client()
            response = await client.get("/recap-token/meta/series/kitsu:42.json")
            self.assertEqual(response.headers["Cache-Control"], "public, max-age=300, stale-while-revalidate=600")
            fetch.assert_awaited_once_with("7", 1)
            from app.services.db import set_jikan_episode_flags
            set_jikan_episode_flags("7", 1, False, True)
            response = await client.get("/recap-token/meta/series/kitsu:42.json")
            self.assertEqual(response.headers["Cache-Control"], "public, max-age=86400, stale-while-revalidate=604800")
            self.assertTrue((await response.get_json())["meta"]["videos"][0]["title"].startswith("[Recap] "))
