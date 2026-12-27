import tests  # noqa: F401  isort: skip

import datetime
import json
import os
import sys
import types
import unittest
from unittest.mock import AsyncMock, patch

import mongomock

sys.modules.setdefault("google_play_scraper", types.ModuleType("google_play_scraper"))

from quart import Quart

from app.routes.catalog.discovery import builder as discovery_builder
from app.routes.catalog.discovery import handler as discovery_handler
from app.routes.catalog.sorting.content_filters import apply_content_filters


def _make_media(kitsu_id: str, title: str, **extra):
    return {
        "id": f"kitsu:{kitsu_id}",
        "kitsu_id": kitsu_id,
        "anilist_id": None,
        "mal_id": None,
        "name": title,
        "title_obj": {"english": title, "romaji": title, "native": title},
        "poster": f"https://media.kitsu.app/{kitsu_id}.jpg",
        "type": "series",
        "genres": ["Action"],
        "tags": [],
        **extra,
    }


class TestV160StressFixesRound3(unittest.IsolatedAsyncioTestCase):
    async def test_fix1a_handler_ignores_long_expired_subgenre_and_keeps_recent_expired(self):
        mongo_db = mongomock.MongoClient().test
        now = datetime.datetime.now(datetime.UTC).replace(tzinfo=None)
        col = mongo_db.get_collection("discovery_catalogs_cache")

        fresh_mon = _make_media("101", "Fresh Monday Show", airing_day="Monday", is_today=False)
        fresh_tue = _make_media("102", "Fresh Tuesday Show", airing_day="Tuesday", is_today=False)
        stale_sep = _make_media("999", "September Leftover", airing_day="Monday", is_today=False)
        next_season_item = _make_media("201", "Recent Next Season Show", season="WINTER")
        current_season_item = _make_media("202", "Base Current Season Show", season="FALL")

        col.insert_many([
            {
                "catalog_id": "anisync_schedule",
                "metas": [fresh_mon, fresh_tue],
                "expires_at": now + datetime.timedelta(hours=10),
            },
            {
                "catalog_id": "anisync_schedule:Monday",
                "metas": [stale_sep],
                "expires_at": now - datetime.timedelta(days=90),
            },
            {
                "catalog_id": "anisync_seasonal",
                "metas": [current_season_item],
                "expires_at": now + datetime.timedelta(hours=10),
            },
            {
                "catalog_id": "anisync_seasonal:Next Season",
                "metas": [next_season_item],
                "expires_at": now - datetime.timedelta(hours=1),
            },
        ])

        app = Quart(__name__)
        user = {"enable_discovery_catalogs": True, "hide_nsfw": False, "discover_source": "blend"}

        async def fake_format(metas, *_args, **_kwargs):
            return list(metas)

        with (
            patch.object(discovery_handler, "db", mongo_db),
            patch.object(discovery_handler, "format_catalog_metas_async", side_effect=fake_format),
            patch.object(discovery_handler, "trigger_discovery_catalogs_prefetch") as prefetch_mock,
            patch("app.routes.catalog.sorting.content_filters.movie_release_dates", new=AsyncMock(return_value=({}, False))),
        ):
            async with app.test_request_context("/tok/catalog/series/anisync_schedule/genre=Monday.json"):
                resp = await discovery_handler.handle_discovery_catalog(
                    user, "u1", "series", "anisync_schedule", {"genre": "Monday"}
                )
            mon_payload = json.loads(await resp.get_data(as_text=True))
            self.assertEqual([m["name"] for m in mon_payload["metas"]], ["Fresh Monday Show"])

            async with app.test_request_context("/tok/catalog/series/anisync_seasonal/genre=Next%20Season.json"):
                resp2 = await discovery_handler.handle_discovery_catalog(
                    user, "u1", "series", "anisync_seasonal", {"genre": "Next Season"}
                )
            next_payload = json.loads(await resp2.get_data(as_text=True))
            self.assertEqual([m["name"] for m in next_payload["metas"]], ["Recent Next Season Show"])
            prefetch_mock.assert_called_with(wake=True)

    async def test_fix1b_builder_cleanup_only_deletes_long_expired_leftover_blend_docs(self):
        mongo_db = mongomock.MongoClient().test
        now = datetime.datetime.now(datetime.UTC).replace(tzinfo=None)
        col = mongo_db.get_collection("discovery_catalogs_cache")

        col.insert_many([
            {
                "catalog_id": "anisync_schedule:Monday",
                "metas": [{"id": "old"}],
                "expires_at": now - datetime.timedelta(days=90),
            },
            {
                "catalog_id": "anisync_seasonal:Next Season",
                "metas": [{"id": "old_active_key"}],
                "expires_at": now - datetime.timedelta(days=90),
            },
            {
                "catalog_id": "anisync_recent_leftover",
                "metas": [{"id": "recent"}],
                "expires_at": now - datetime.timedelta(hours=1),
            },
            {
                "catalog_id": "anisync_old_anilist_doc",
                "source": "anilist",
                "metas": [{"id": "al"}],
                "expires_at": now - datetime.timedelta(days=90),
            },
        ])

        empty_supp = {
            k: []
            for k in (
                "jikan_pop", "jikan_airing", "jikan_top", "jikan_movies", "jikan_season_now",
                "jikan_schedule", "jikan_fav", "kitsu_pop", "kitsu_rating", "kitsu_airing",
                "kitsu_season", "kitsu_movie",
            )
        }
        with (
            patch.object(discovery_builder, "db", mongo_db),
            patch.object(discovery_builder.anilist_api, "_gql", new=AsyncMock(return_value={"data": {}})),
            patch.object(discovery_builder, "fetch_supplemental_discovery_data", new=AsyncMock(return_value=empty_supp)),
            patch.object(discovery_builder, "bulk_resolve_to_kitsu", new=AsyncMock(return_value={})),
            patch("app.services.kitsu_art.fill_missing_posters", new=AsyncMock()),
            patch("app.api.mal.get_anime_ranking", new=AsyncMock(return_value=[])),
            patch("app.api.mal.get_seasonal_anime", new=AsyncMock(return_value=[])),
            patch("app.lib.meta_providers.bg_warm_anizip", new=AsyncMock()),
        ):
            await discovery_builder.update_discovery_catalogs_cache()

        remaining = list(col.find({}, {"catalog_id": 1, "source": 1, "_id": 0}))
        remaining_ids = {(d["catalog_id"], d.get("source")) for d in remaining}
        self.assertNotIn(("anisync_schedule:Monday", None), remaining_ids)
        self.assertIn(("anisync_seasonal:Next Season", None), remaining_ids)
        self.assertIn(("anisync_recent_leftover", None), remaining_ids)
        self.assertIn(("anisync_old_anilist_doc", "anilist"), remaining_ids)

    async def test_fix2_kitsu_rows_with_tags_only_are_kept_unless_tag_excluded(self):
        kids_kitsu = {
            "id": "kitsu:51045",
            "kitsu_id": "51045",
            "anilist_id": None,
            "mal_id": None,
            "genres": [],
            "tags": ["Kids"],
        }
        empty_kitsu = {
            "id": "kitsu:99999",
            "kitsu_id": "99999",
            "anilist_id": None,
            "mal_id": None,
            "genres": [],
            "tags": [],
        }

        kept = await apply_content_filters(
            [kids_kitsu, empty_kitsu],
            {"excluded_genres": ["Comedy"]},
            "anisync_trending",
            context="catalog",
        )
        self.assertEqual(kept, [kids_kitsu])

        dropped_by_tag = await apply_content_filters(
            [kids_kitsu],
            {"excluded_tags": ["Kids"]},
            "anisync_trending",
            context="catalog",
        )
        self.assertEqual(dropped_by_tag, [])


if __name__ == "__main__":
    unittest.main()
