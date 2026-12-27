import tests  # noqa: F401  isort: skip

import unittest
from unittest.mock import AsyncMock, patch

import mongomock

from app.api import kitsu as api
from app.factory import create_app
from app.routes.catalog.watchlist import kitsu as catalog
from app.services import dub_service


class Paging(unittest.IsolatedAsyncioTestCase):
    async def test_filtered_shuffled_pages(self):
        database = mongomock.MongoClient().rows
        entries = [{"kitsu_id": str(i), "anime": {"canonicalTitle": str(i), "subtype": "Movie"}} for i in range(1, 25)]
        database.id_cache.insert_many([{"kitsu_id": i, "mal_id": str(i)} for i in range(1, 25)])
        dubbed = set(range(2, 25, 2))
        user = {"uid": "test", "catalog_configs": {"kitsu_current": {"shuffle": True, "dubbed": True}}}
        app = create_app()
        with (
            patch.object(catalog, "active_kitsu_link", return_value="test"),
            patch.object(catalog, "kitsu_link_is_current", return_value=True),
            patch.object(catalog, "get_cached_kitsu_library", AsyncMock(return_value=api.LibraryResult(entries, True))),
            patch.object(catalog, "format_catalog_metas_async", AsyncMock(side_effect=lambda metas, *_: metas)),
            patch.object(dub_service, "db", database),
            patch.object(dub_service, "get_dubbed_mal_ids", AsyncMock(return_value=dubbed)),
        ):
            ids = []
            for offset in (0, 4, 8):
                async with app.test_request_context("/test?limit=4"):
                    response = await catalog.handle_kitsu_catalog(user, "test", "anime", "kitsu_current", {"skip": offset})
                    metas = (await response.get_json())["metas"]
                    self.assertEqual(len(metas), 4)
                    self.assertTrue(all(m["type"] == "movie" for m in metas))
                    ids.extend(int(m["kitsu_id"]) for m in metas)
            self.assertCountEqual(ids, dubbed)

    async def test_pagination_cycle(self):
        for fetch in (api.get_library, api.get_favorites):
            pages = [{"data": [], "links": {"next": next_page}} for next_page in ("?page=2", "?page=3", "?page=2")]
            with patch.object(api, "_edge", AsyncMock(side_effect=pages)) as read:
                self.assertFalse((await fetch("token", "9")).complete)
                self.assertEqual(read.await_count, 3)

    async def test_missing_data_is_incomplete(self):
        with patch.object(api, "_edge", AsyncMock(return_value={"links": {}})):
            self.assertFalse((await api.get_favorites("token", "9")).complete)

    def test_combined_movie_and_release_badge_without_episode_count(self):
        from datetime import UTC, datetime

        from app.routes.catalog.watchlist.combined.airing import compute_comb_flags
        from app.routes.catalog.watchlist.combined.formatter import format_combined_page_metas
        from app.routes.catalog.watchlist.combined.merger import merge_tracker_entries

        anime = {"canonicalTitle": "Film", "subtype": "Movie", "startDate": "2026-02-01"}
        rows = merge_tracker_entries([], [], [], [{"kitsu_id": "9", "progress": 0, "anime": anime}])
        now = int(datetime(2026, 2, 2, tzinfo=UTC).timestamp())
        self.assertTrue(compute_comb_flags(rows[0], {}, now)[0])
        self.assertEqual(format_combined_page_metas(rows, {}, "owner", "completed", {}, {})[0]["type"], "movie")

    def test_combined_shuffle_pages_ignore_input_order(self):
        from app.routes.catalog.watchlist.combined.sorter import sort_and_paginate_combined_items

        catalog_id = "comb_watching"
        user = {"uid": "owner", "catalog_configs": {catalog_id: {"shuffle": True}}}
        rows = [{"kitsu_id": str(i)} for i in range(40)]
        found = []
        for start in range(0, 40, 5):
            rotated = rows[start:] + rows[:start]
            page = sort_and_paginate_combined_items(rotated, user, catalog_id, "watching", {}, offset=start, page_limit=5)
            found.extend(row["kitsu_id"] for row in page)
        self.assertCountEqual(found, [row["kitsu_id"] for row in rows])
