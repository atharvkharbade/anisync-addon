import tests  # noqa: F401  isort: skip

import time
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import mongomock

from app.factory import create_app
from app.routes.catalog.discovery import builder as discovery_builder
from app.routes.catalog.discovery.constants import build_anilist_discovery_queries
from app.routes.catalog.discovery.fetchers import parse_kitsu_discovery_payload
from app.routes.catalog.formatting import format_catalog_metas
from app.routes.catalog.search import handle_search_catalog
from app.routes.catalog.sorting import apply_content_filters
from app.routes.catalog.watchlist import anilist as al_watchlist
from app.routes.catalog.watchlist import mal as mal_watchlist
from app.routes.catalog.watchlist import simkl as simkl_watchlist
from app.routes.catalog.watchlist.combined.formatter import format_combined_page_metas
from app.routes.ui.config_form import handle_configure_form
from app.services.recommendations import cache as rec_cache
from app.services.recommendations import fetchers as rec_fetchers


class TestStressFixes(unittest.IsolatedAsyncioTestCase):
    async def test_fix1_badge_poster_urls_omit_uid(self):
        uid = "2000002"
        user = {
            "uid": uid,
            "enable_new_episodes_badge": True,
            "badge_style": "modern",
            "title_language": "english",
            "mal_access_token": "mal-tok",
            "mal_enabled": True,
            "anilist_token": "al-tok",
            "anilist_id": "123",
            "anilist_enabled": True,
            "simkl_access_token": "simkl-tok",
            "simkl_enabled": True,
        }

        combined_item = {
            "mal_id": "21",
            "anilist_id": "21",
            "kitsu_id": "12",
            "mal_item": {
                "node": {
                    "id": 21,
                    "title": "One Piece",
                    "main_picture": {"large": "https://cdn.myanimelist.net/images/anime/1/1l.jpg"},
                    "num_episodes": 1100,
                    "media_type": "tv",
                    "my_list_status": {"status": "watching", "num_episodes_watched": 1},
                }
            },
            "anilist_item": {
                "progress": 1,
                "media": {
                    "id": 21,
                    "title": {"english": "One Piece", "romaji": "One Piece"},
                    "coverImage": {"large": "https://s4.anilist.co/file/anilistcdn/media/anime/cover/large/1.jpg"},
                    "episodes": 1100,
                    "format": "TV",
                },
            },
        }
        with (
            patch("app.routes.catalog.formatting.prefetch_simkl_cache_titles", return_value={}),
            patch("app.routes.catalog.watchlist.combined.formatter.compute_comb_flags", return_value=(True, False, 1)),
        ):
            comb_metas = format_combined_page_metas([combined_item], user, uid, "watching", {}, {"mal:21": "12"})
        comb_poster = comb_metas[0]["poster"]
        self.assertIn("/badge/poster/", comb_poster)
        self.assertNotIn(uid, comb_poster)

        # Landscape badge URL derived from portrait badge poster must also omit uid
        with patch("app.lib.meta_providers.enrich_catalog_metas_artwork", return_value={}):
            formatted_land = format_catalog_metas(
                comb_metas, {**user, "catalog_configs": {"comb_watching": {"shape": "landscape"}}}, "series", "comb_watching"
            )
        self.assertIn("/badge/poster/", formatted_land[0]["poster"])
        self.assertIn("_land.jpg", formatted_land[0]["poster"])
        self.assertNotIn(uid, formatted_land[0]["poster"])

        app = create_app()
        airing_bulk = {
            "21": {
                "id": 21,
                "status": "RELEASING",
                "format": "TV",
                "nextAiringEpisode": {"episode": 5, "airingAt": int(time.time()) + 3600},
            }
        }
        # MAL watchlist item
        mal_entry = {
            "node": {
                "id": 21,
                "title": "One Piece",
                "status": "currently_airing",
                "main_picture": {"large": "https://cdn.myanimelist.net/images/anime/1/1l.jpg"},
                "num_episodes": 1100,
                "media_type": "tv",
                "my_list_status": {"status": "watching", "num_episodes_watched": 1},
            },
            "list_status": {"status": "watching", "num_episodes_watched": 1},
        }
        with (
            patch("app.services.db.get_or_refresh_mal_token", new=AsyncMock(return_value="mal-tok")),
            patch("app.routes.catalog.watchlist.mal.get_cached_mal_user_anime_list", new=AsyncMock(return_value=[mal_entry])),
            patch("app.routes.catalog.watchlist.mal.fetch_anilist_details_in_bulk", new=AsyncMock(return_value=airing_bulk)),
            patch("app.routes.catalog.watchlist.mal.schedule_watchlist_kitsu_resolution"),
            patch("app.routes.catalog.watchlist.mal.format_catalog_metas_async", new=AsyncMock(side_effect=lambda metas, *_: metas)),
            patch("app.lib.id_resolver.bulk_resolve_to_kitsu", new=AsyncMock(return_value={"mal:21": "12"})),
        ):
            async with app.test_request_context("/"):
                resp = await mal_watchlist.handle_mal_catalog(user, uid, "series", "mal_watching", {})
                mal_metas = (await resp.get_json())["metas"]
        self.assertIn("/badge/poster/", mal_metas[0]["poster"])
        self.assertIn("v=hd_poster_v3", mal_metas[0]["poster"])
        self.assertNotIn(uid, mal_metas[0]["poster"])

        # AniList watchlist item
        al_entry = {
            "progress": 1,
            "media": {
                "id": 21,
                "title": {"english": "One Piece", "romaji": "One Piece"},
                "coverImage": {"large": "https://s4.anilist.co/file/anilistcdn/media/anime/cover/large/1.jpg"},
                "episodes": 1100,
                "format": "TV",
                "status": "RELEASING",
                "nextAiringEpisode": {"episode": 5, "airingAt": int(time.time()) + 3600},
            },
        }
        with (
            patch(
                "app.routes.catalog.watchlist.anilist.get_cached_anilist_user_anime_list",
                new=AsyncMock(return_value={"lists": [{"entries": [al_entry]}]}),
            ),
            patch("app.routes.catalog.watchlist.anilist.bulk_resolve_to_kitsu", new=AsyncMock(return_value={"anilist:21": "12"})),
            patch("app.routes.catalog.watchlist.anilist.schedule_watchlist_kitsu_resolution"),
            patch("app.routes.catalog.watchlist.anilist.format_catalog_metas_async", new=AsyncMock(side_effect=lambda metas, *_: metas)),
        ):
            async with app.test_request_context("/"):
                resp = await al_watchlist.handle_anilist_catalog(user, uid, "series", "anilist_watching", {})
                al_metas = (await resp.get_json())["metas"]
        self.assertIn("/badge/poster/", al_metas[0]["poster"])
        self.assertIn("v=hd_poster_v3", al_metas[0]["poster"])
        self.assertNotIn(uid, al_metas[0]["poster"])

        # Simkl watchlist item
        simkl_entry = {
            "status": "watching",
            "watched_episodes_count": 1,
            "total_episodes_count": 1100,
            "show": {
                "title": "One Piece",
                "ids": {"simkl": 12345, "mal": "21", "anilist": "21"},
                "poster": "poster_hash",
                "anime_type": "series",
            },
        }
        with (
            patch("app.routes.catalog.watchlist.simkl.get_cached_simkl_user_anime_list", new=AsyncMock(return_value=[simkl_entry])),
            patch("app.routes.catalog.watchlist.simkl.fetch_anilist_details_in_bulk", new=AsyncMock(return_value=airing_bulk)),
            patch("app.routes.catalog.watchlist.simkl.schedule_watchlist_kitsu_resolution"),
            patch("app.routes.catalog.watchlist.simkl.format_catalog_metas_async", new=AsyncMock(side_effect=lambda metas, *_: metas)),
            patch("app.lib.id_resolver.bulk_resolve_to_kitsu", new=AsyncMock(return_value={"simkl:12345": "12"})),
            patch("app.routes.catalog.formatting.prefetch_simkl_cache_titles", return_value={}),
        ):
            async with app.test_request_context("/"):
                resp = await simkl_watchlist.handle_simkl_catalog(user, uid, "series", "simkl_watching", {})
                simkl_metas = (await resp.get_json())["metas"]
        self.assertIn("/badge/poster/", simkl_metas[0]["poster"])
        self.assertIn("v=hd_poster_v3", simkl_metas[0]["poster"])
        self.assertNotIn(uid, simkl_metas[0]["poster"])

    async def test_fix2_japanese_native_titles_in_discovery_and_recs(self):
        # Discovery query includes native
        queries = build_anilist_discovery_queries("FALL", "WINTER", 2026, 2027)
        for q in queries:
            self.assertIn("native", q)

        # Build discovery cache with fake AniList item having native title and verify format_catalog_metas picks it
        db = mongomock.MongoClient().test
        fake_media = {
            "id": 154587,
            "idMal": 52991,
            "genres": ["Adventure", "Fantasy"],
            "format": "TV",
            "duration": 24,
            "averageScore": 91,
            "popularity": 300000,
            "episodes": 28,
            "status": "FINISHED",
            "tags": [],
            "startDate": {"year": 2023, "month": 9, "day": 29},
            "seasonYear": 2023,
            "title": {
                "english": "Frieren: Beyond Journey's End",
                "romaji": "Sousou no Frieren",
                "native": "葬送のフリーレン",
                "userPreferred": "Sousou no Frieren",
            },
            "coverImage": {"extraLarge": "https://s4.anilist.co/file/frieren.jpg"},
            "bannerImage": None,
            "description": "An elf mage.",
            "nextAiringEpisode": None,
        }
        gql_resp = {"data": {"trending": {"media": [fake_media]}}}
        empty_supp = {k: [] for k in (
            "jikan_pop", "jikan_airing", "jikan_top", "jikan_movies", "jikan_season_now",
            "jikan_schedule", "jikan_fav", "kitsu_pop", "kitsu_rating", "kitsu_airing",
            "kitsu_season", "kitsu_movie",
        )}
        with (
            patch.object(discovery_builder, "db", db),
            patch.object(discovery_builder.anilist_api, "_gql", new=AsyncMock(return_value=gql_resp)),
            patch.object(discovery_builder, "fetch_supplemental_discovery_data", new=AsyncMock(return_value=empty_supp)),
            patch.object(discovery_builder, "bulk_resolve_to_kitsu", new=AsyncMock(return_value={"anilist:154587": "46604", "mal:52991": "46604"})),
            patch("app.services.kitsu_art.fill_missing_posters", new=AsyncMock()),
            patch("app.api.mal.get_anime_ranking", new=AsyncMock(return_value=[])),
            patch("app.api.mal.get_seasonal_anime", new=AsyncMock(return_value=[])),
            patch("app.lib.meta_providers.bg_warm_anizip", new=AsyncMock()),
        ):
            result_metas = await discovery_builder.update_discovery_catalogs_cache()
        trending = result_metas["anisync_trending"]
        self.assertEqual(trending[0]["title_obj"]["native"], "葬送のフリーレン")

        with patch("app.lib.meta_providers.enrich_catalog_metas_artwork", return_value={}):
            jp_formatted = format_catalog_metas(
                trending, {"title_language": "japanese", "hide_nsfw": True}, "series", "anisync_trending"
            )
        self.assertEqual(jp_formatted[0]["name"], "葬送のフリーレン")

        # Verify recommendation fetchers & popular fallbacks queries also request native
        seen_rec_queries = []

        async def _capture_rec_gql(token, query, variables=None):
            seen_rec_queries.append(query)
            if "recommendations(" in query:
                return {"data": {"page_0": {"pageInfo": {"hasNextPage": False}, "recommendations": []}}}
            return {"data": {"Page": {"pageInfo": {"hasNextPage": False}, "media": [fake_media]}}}

        rec_db = mongomock.MongoClient().test
        with (
            patch.object(rec_fetchers.anilist_api, "_gql", side_effect=_capture_rec_gql),
            patch.object(rec_cache.anilist_api, "_gql", side_effect=_capture_rec_gql),
            patch.object(rec_cache, "popular_fallbacks_collection", rec_db.popular_fallbacks),
        ):
            await rec_fetchers._fetch_anilist_seed_batch(None, [154587], {154587: 1})
            await rec_cache.update_popular_fallbacks_cache()
        self.assertEqual(len(seen_rec_queries), 2)
        for q in seen_rec_queries:
            self.assertIn("native", q)
        pool_doc = rec_db.popular_fallbacks.find_one({"_id": rec_cache.POPULAR_POOL_ID})
        self.assertEqual(pool_doc["items"][0]["title_obj"]["native"], "葬送のフリーレン")

    async def test_fix3_custom_poster_pattern_validation(self):
        invalid_urls = [
            "http://example.com/{kitsu_id}.jpg",
            "javascript:alert(1)",
            "https://host:8080/{kitsu_id}.jpg",
            "https://u:p@host/{kitsu_id}.jpg",
            "https://img.example/{bad_placeholder}.jpg",
            "https://img.example/{kitsu_id}/{season}.jpg",
        ]
        for bad in invalid_urls:
            with self.subTest(bad=bad):
                user = {"uid": "u1", "custom_poster_pattern": "https://old.example/{imdb_id}.jpg"}
                with patch("app.routes.ui.config_form._save_preferences") as save:
                    result, status = await handle_configure_form(user, {"custom_poster_pattern": bad})
                self.assertEqual(status, 400)
                self.assertIn("Poster URL pattern", result["message"])
                save.assert_not_called()

        users = mongomock.MongoClient().test.users
        base_user = {"uid": "u1", "manifest_token": "tok", "allow_legacy_uid": False, "is_guest": True, "poster_provider": "none"}
        users.insert_one(dict(base_user))
        with (
            patch("app.routes.ui.config_form.users_collection", users),
            patch("app.routes.ui.config_form.invalidate_user_watchlist_cache"),
        ):
            # Supported placeholders save cleanly and switch poster_provider to custom when omitted
            for valid in (
                "https://img.example/{imdb_id}.jpg",
                "https://cdn.example/{shape}/{endpoint}/{tmdb_id}/{tvdb_id}/{kitsu_id}/{mal_id}/{anilist_id}/{id}.jpg",
            ):
                cur = users.find_one({"uid": "u1"}, {"_id": 0})
                res = await handle_configure_form(cur, {"custom_poster_pattern": f" {valid} "})
                self.assertIsNone(res)
                saved = users.find_one({"uid": "u1"})
                self.assertEqual(saved["custom_poster_pattern"], valid)
                self.assertEqual(saved["poster_provider"], "custom")

            # Empty clears custom_poster_pattern and resets poster_provider from custom to none
            cur = users.find_one({"uid": "u1"}, {"_id": 0})
            res = await handle_configure_form(cur, {"custom_poster_pattern": ""})
            self.assertIsNone(res)
            cleared = users.find_one({"uid": "u1"})
            self.assertNotIn("custom_poster_pattern", cleared)
            self.assertEqual(cleared["poster_provider"], "none")

    async def test_fix4_kitsu_discovery_categories_and_filter_safety_net(self):
        payload = {
            "data": [
                {
                    "id": "856",
                    "type": "anime",
                    "attributes": {
                        "canonicalTitle": "Crayon Shin-chan",
                        "titles": {"en": "Crayon Shin-chan", "en_jp": "Crayon Shin-chan"},
                        "posterImage": {"large": "https://media.kitsu.app/856.jpg"},
                        "subtype": "TV",
                        "status": "current",
                        "startDate": "1992-04-13",
                        "averageRating": "75.0",
                        "episodeCount": 1200,
                        "synopsis": "Shin-chan.",
                    },
                    "relationships": {
                        "categories": {"data": [{"type": "categories", "id": "1"}, {"type": "categories", "id": "2"}, {"type": "categories", "id": "3"}]}
                    },
                }
            ],
            "included": [
                {"id": "1", "type": "categories", "attributes": {"title": "Comedy"}},
                {"id": "2", "type": "categories", "attributes": {"title": "Science Fiction"}},
                {"id": "3", "type": "categories", "attributes": {"title": "Slapstick"}},
            ],
        }
        items = parse_kitsu_discovery_payload(payload)
        self.assertEqual(items[0]["_categories"], ["Comedy", "Science Fiction", "Slapstick"])

        db = mongomock.MongoClient().test
        supp = {k: [] for k in (
            "jikan_pop", "jikan_airing", "jikan_top", "jikan_movies", "jikan_season_now",
            "jikan_schedule", "jikan_fav", "kitsu_pop", "kitsu_rating", "kitsu_airing",
            "kitsu_season", "kitsu_movie",
        )}
        supp["kitsu_airing"] = items
        with (
            patch.object(discovery_builder, "db", db),
            patch.object(discovery_builder.anilist_api, "_gql", new=AsyncMock(return_value={"data": {}})),
            patch.object(discovery_builder, "fetch_supplemental_discovery_data", new=AsyncMock(return_value=supp)),
            patch.object(discovery_builder, "bulk_resolve_to_kitsu", new=AsyncMock(return_value={})),
            patch("app.services.kitsu_art.fill_missing_posters", new=AsyncMock()),
            patch("app.api.mal.get_anime_ranking", new=AsyncMock(return_value=[])),
            patch("app.api.mal.get_seasonal_anime", new=AsyncMock(return_value=[])),
            patch("app.lib.meta_providers.bg_warm_anizip", new=AsyncMock()),
        ):
            built = await discovery_builder.update_discovery_catalogs_cache()

        shinchan = built["anisync_trending"][0]
        self.assertEqual(shinchan["genres"], ["Comedy", "Sci-Fi"])
        self.assertEqual(shinchan["tags"], ["Slapstick"])

        # apply_content_filters drops Shin-chan when Comedy is excluded
        filtered = await apply_content_filters(
            [shinchan], {"excluded_genres": ["Comedy"]}, "anisync_trending", context="catalog"
        )
        self.assertEqual(filtered, [])

        # Narrow safety net: Kitsu-only row with empty genres is dropped ONLY when exclusions are active
        kitsu_empty = {"id": "kitsu:5443", "kitsu_id": "5443", "anilist_id": None, "mal_id": None, "genres": []}
        other_empty = {"id": "kitsu:1", "kitsu_id": "1", "anilist_id": "1", "mal_id": "1", "genres": []}
        self.assertEqual(
            await apply_content_filters([kitsu_empty, other_empty], {}, "anisync_trending", context="catalog"),
            [kitsu_empty, other_empty],
        )
        self.assertEqual(
            await apply_content_filters(
                [kitsu_empty, other_empty], {"excluded_genres": ["Comedy"]}, "anisync_trending", context="catalog"
            ),
            [other_empty],
        )

    async def test_fix5_whitespace_only_search_returns_empty_without_kitsu_or_cache(self):
        app = create_app()
        client = MagicMock(get=AsyncMock())
        mock_col = MagicMock()
        with (
            patch("app.services.db.db", MagicMock(get_collection=MagicMock(return_value=mock_col))),
            patch("app.routes.catalog.search.get_client", return_value=client),
        ):
            async with app.test_request_context("/"):
                resp = await handle_search_catalog({"uid": "u1"}, "u1", "series", "anisync_search", {"search": "   "})
                data = await resp.get_json()
        self.assertEqual(data, {"metas": []})
        client.get.assert_not_called()
        mock_col.find_one.assert_not_called()
        mock_col.update_one.assert_not_called()


if __name__ == "__main__":
    unittest.main()
