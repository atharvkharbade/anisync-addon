import tests  # noqa: F401  isort: skip

import asyncio
import unittest
from unittest.mock import AsyncMock, patch

import app.routes.catalog as catalog
import app.routes.catalog.watchlist as watchlist
from app.factory import create_app
from app.routes.catalog.watchlist import (
    fetch_anilist_details_in_bulk,
    get_cached_anilist_user_anime_list,
    get_cached_mal_user_anime_list,
    get_cached_simkl_user_anime_list,
    handle_anilist_catalog,
    handle_combined_catalog,
    handle_mal_catalog,
    handle_simkl_catalog,
)
from app.routes.catalog.watchlist.common import _watchlist_kitsu_bg_tasks, schedule_watchlist_kitsu_resolution


class TestWatchlistSubpackage(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = create_app()

    def test_exports(self):
        expected_exports = [
            "get_cached_mal_user_anime_list",
            "get_cached_anilist_user_anime_list",
            "get_cached_simkl_user_anime_list",
            "fetch_anilist_details_in_bulk",
            "handle_combined_catalog",
            "handle_simkl_catalog",
            "handle_mal_catalog",
            "handle_anilist_catalog",
        ]
        for name in expected_exports:
            self.assertTrue(hasattr(watchlist, name), f"Missing {name} on watchlist")
            self.assertTrue(callable(getattr(watchlist, name)), f"{name} is not callable on watchlist")
            self.assertTrue(hasattr(catalog, name), f"Missing {name} on catalog")
            self.assertTrue(callable(getattr(catalog, name)), f"{name} is not callable on catalog")

    def test_submodules_exist(self):
        import app.routes.catalog.watchlist.anilist as anilist
        import app.routes.catalog.watchlist.combined as combined
        import app.routes.catalog.watchlist.common as common
        import app.routes.catalog.watchlist.mal as mal
        import app.routes.catalog.watchlist.simkl as simkl

        self.assertTrue(callable(common.get_cached_mal_user_anime_list))
        self.assertTrue(callable(combined.handle_combined_catalog))
        self.assertTrue(callable(simkl.handle_simkl_catalog))
        self.assertTrue(callable(mal.handle_mal_catalog))
        self.assertTrue(callable(anilist.handle_anilist_catalog))

    def test_disabled_trackers_return_empty(self):
        async def run_checks():
            async with self.app.test_request_context("/"):
                user = {"mal_enabled": False, "anilist_enabled": False, "simkl_enabled": False}
                res_mal = await handle_mal_catalog(user, "test_user", "anime", "mal_watching", {})
                res_al = await handle_anilist_catalog(user, "test_user", "anime", "anilist_watching", {})
                res_simkl = await handle_simkl_catalog(user, "test_user", "anime", "simkl_watching", {})
                res_comb = await handle_combined_catalog(user, "test_user", "anime", "comb_watching", {})

                # Each returns a Response with JSON containing "metas": []
                json_mal = await res_mal.get_json()
                json_al = await res_al.get_json()
                json_simkl = await res_simkl.get_json()
                json_comb = await res_comb.get_json()

                self.assertEqual(json_mal.get("metas"), [])
                self.assertEqual(json_al.get("metas"), [])
                self.assertEqual(json_simkl.get("metas"), [])
                self.assertEqual(json_comb.get("metas"), [])

        asyncio.run(run_checks())


class TestWatchlistKitsuResolution(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        _watchlist_kitsu_bg_tasks.clear()

    async def asyncTearDown(self):
        # Wait for any lingering tasks
        if _watchlist_kitsu_bg_tasks:
            await asyncio.gather(*list(_watchlist_kitsu_bg_tasks), return_exceptions=True)
        _watchlist_kitsu_bg_tasks.clear()

    @patch("app.routes.catalog.watchlist.common.kitsu_id_from_kitsu_mappings", new_callable=AsyncMock)
    async def test_schedule_watchlist_kitsu_resolution_runs_background_task(
        self,
        mock_kitsu_mappings,
    ):
        mock_kitsu_mappings.return_value = "50990"
        items = [("anilist", "208025", "12345"), ("mal", "54321", None)]

        schedule_watchlist_kitsu_resolution(items)
        self.assertEqual(len(_watchlist_kitsu_bg_tasks), 1)

        # Await the background task
        await asyncio.gather(*list(_watchlist_kitsu_bg_tasks))

        self.assertEqual(len(_watchlist_kitsu_bg_tasks), 0)
        self.assertEqual(mock_kitsu_mappings.call_count, 2)
        mock_kitsu_mappings.assert_any_call("anilist", "208025", mal_id="12345")
        mock_kitsu_mappings.assert_any_call("mal", "54321", mal_id=None)

    @patch("app.routes.catalog.watchlist.common.kitsu_id_from_kitsu_mappings", new_callable=AsyncMock)
    async def test_schedule_watchlist_kitsu_resolution_caps_at_10_items(
        self,
        mock_kitsu_mappings,
    ):
        mock_kitsu_mappings.return_value = "50990"
        items = [("anilist", str(i), None) for i in range(100, 120)]  # 20 items

        schedule_watchlist_kitsu_resolution(items)
        self.assertEqual(len(_watchlist_kitsu_bg_tasks), 1)

        await asyncio.gather(*list(_watchlist_kitsu_bg_tasks))
        self.assertEqual(mock_kitsu_mappings.call_count, 10)

    def test_empty_unmapped_items_no_task_created(self):
        schedule_watchlist_kitsu_resolution([])
        self.assertEqual(len(_watchlist_kitsu_bg_tasks), 0)
