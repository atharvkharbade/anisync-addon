import tests  # noqa: F401  isort: skip

import asyncio
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import app.services.recommendations as recs_pkg
import app.services.recommendations.engine as engine
from app.services.recommendations import _update_recommendations_cache_impl, fetch_user_watchlist_history
from app.services.recommendations import cache as rec_cache
from app.services.recommendations.pipeline.padding import apply_sorting_order


class TestRecommendationsSubpackage(unittest.IsolatedAsyncioTestCase):
    def test_reexports_on_engine_and_package(self):
        symbols = [
            "fetch_user_watchlist_history",
            "_update_recommendations_cache_impl",
        ]
        for sym in symbols:
            self.assertTrue(hasattr(engine, sym), f"Missing {sym} on engine")
            self.assertTrue(callable(getattr(engine, sym)), f"{sym} not callable on engine")
            self.assertTrue(hasattr(recs_pkg, sym), f"Missing {sym} on recs_pkg")
            self.assertTrue(callable(getattr(recs_pkg, sym)), f"{sym} not callable on recs_pkg")

    def test_submodules_exist(self):
        import app.services.recommendations.history as history
        import app.services.recommendations.pipeline as pipeline

        self.assertTrue(callable(history.fetch_user_watchlist_history))
        self.assertTrue(callable(pipeline._update_recommendations_cache_impl))

    async def test_update_recommendations_cache_disabled_user(self):
        with patch("app.services.recommendations.pipeline.get_user", return_value={"enable_recommendations": False}):
            with patch("app.services.recommendations.pipeline.get_popular_fallbacks") as mock_fallbacks:
                await _update_recommendations_cache_impl("test_user")
                mock_fallbacks.assert_not_called()

    async def test_fetch_user_watchlist_history_mock(self):
        mock_user = {
            "mal_access_token": "token",
            "mal_enabled": True,
            "anilist_token": None,
            "simkl_access_token": None,
        }
        mock_mal_res = {
            "data": [
                {
                    "node": {
                        "id": 1,
                        "title": "Cowboy Bebop",
                        "my_list_status": {"status": "completed", "score": 10},
                        "genres": [{"name": "Action"}, {"name": "Sci-Fi"}],
                    }
                }
            ]
        }
        fake_db = MagicMock()
        fake_db.fribb_mappings.find.return_value = []
        fake_db.get_collection.return_value.find.return_value = []

        with patch("app.services.recommendations.history.mal_api.get_user_anime_list", AsyncMock(return_value=mock_mal_res)):
            with patch("app.services.recommendations.history.db", fake_db):
                shows, watched_mal, watched_al, watched_kitsu, watched_titles = await fetch_user_watchlist_history(mock_user, "123")
                self.assertIn("1", shows)
                self.assertEqual(shows["1"]["title"], "Cowboy Bebop")
                self.assertIn("1", watched_mal)
                self.assertIn("cowboy bebop", watched_titles)

    def test_product_sort_preserves_ranking_within_type(self):
        items = [{"id": "a", "type": "series"}, {"id": "b", "type": "movie"}, {"id": "c", "type": "series"}]
        self.assertEqual([item["id"] for item in apply_sorting_order(items, "movies_first")], ["b", "a", "c"])

    async def test_anilist_5_star_normalization(self):
        mock_user = {
            "mal_access_token": None,
            "anilist_token": "al_token",
            "anilist_enabled": True,
            "anilist_id": "999",
            "simkl_access_token": None,
        }
        # User rated show with 5 stars on 5-point scale
        mock_al_collection = {
            "lists": [
                {
                    "entries": [
                        {
                            "score": 5,
                            "recommendationScore": 10,
                            "status": "COMPLETED",
                            "media": {
                                "id": 100,
                                "idMal": 500,
                                "title": {"english": "Frieren"},
                                "genres": ["Fantasy"],
                            },
                        }
                    ]
                }
            ]
        }
        fake_db = MagicMock()
        fake_db.fribb_mappings.find.return_value = []
        fake_db.get_collection.return_value.find.return_value = []

        with patch("app.services.recommendations.history.anilist_api.get_user_anime_list", AsyncMock(return_value=mock_al_collection)):
            with patch("app.services.recommendations.history.db", fake_db):
                shows, _, _, _, _ = await fetch_user_watchlist_history(mock_user, "123")
                self.assertIn("500", shows)
                # 5 stars should be normalized to 10 points (5 * 2)
                self.assertEqual(shows["500"]["rating"], 10)

    async def test_enhance_recommendations_with_deepseek_uses_configured_model(self):
        import json

        from app.services.recommendations.ai_enhancer import enhance_recommendations_with_deepseek
        from config import Config

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "choices": [
                {
                    "message": {
                        "content": json.dumps({"promote": ["1"]})
                    }
                }
            ]
        }

        mock_client = AsyncMock()
        mock_client.post.return_value = mock_resp

        history = [{"title": "Sousou no Frieren", "rating": 10, "genres": ["Fantasy"]}]
        candidates = {"For You": [{"name": "Other", "id": "2"}, {"name": "Frieren", "id": "1", "description": "Synopsis"}]}

        with patch("app.services.recommendations.ai_enhancer.get_client", return_value=mock_client), \
                patch.object(Config, "DEEPSEEK_MODEL", "deepseek-flash"):
            enhanced = await enhance_recommendations_with_deepseek("sk-test-key", history, candidates)

        self.assertEqual(mock_client.post.call_count, 1)
        post_kwargs = mock_client.post.call_args.kwargs
        self.assertEqual(post_kwargs["json"]["model"], "deepseek-flash")
        self.assertEqual(post_kwargs["json"]["thinking"], {"type": "disabled"})
        self.assertEqual(post_kwargs["headers"]["Authorization"], "Bearer sk-test-key")
        self.assertEqual(enhanced["For You"][0]["description"], "Synopsis")
        self.assertEqual(enhanced["For You"][0]["id"], "1")


class TestBackgroundTasks(unittest.IsolatedAsyncioTestCase):

    async def test_recommendations_background_tasks_retention(self):
        """Test that background tasks are held in _background_tasks set until completion."""
        rec_cache._background_tasks.clear()

        # Test trigger_popular_fallbacks_update_background
        async def fake_loop():
            await asyncio.sleep(0.01)

        with patch("app.services.recommendations.cache.popular_fallbacks_loop", side_effect=fake_loop):
            rec_cache.trigger_popular_fallbacks_update_background()
            self.assertEqual(len(rec_cache._background_tasks), 1)
            # Await the task to finish
            task = list(rec_cache._background_tasks)[0]
            await task
            # Give callback a microtick to run
            await asyncio.sleep(0.001)
            self.assertEqual(len(rec_cache._background_tasks), 0)

        # Test trigger_recommendation_update_background
        async def fake_update(uid, force=False):
            await asyncio.sleep(0.01)

        with patch("app.services.recommendations.cache.get_user", return_value={"uid": "u1", "enable_recommendations": True}), \
             patch("app.services.recommendations.cache.recommendations_cache_collection") as cache_collection, \
             patch("app.services.recommendations.cache.uniform", return_value=0), \
             patch("app.services.recommendations.cache.update_recommendations_cache", side_effect=fake_update):
            cache_collection.find_one.return_value = None
            rec_cache.trigger_recommendation_update_background("u1")
            self.assertEqual(len(rec_cache._background_tasks), 1)
            task = list(rec_cache._background_tasks)[0]
            await task
            await asyncio.sleep(0.001)
            self.assertEqual(len(rec_cache._background_tasks), 0)
