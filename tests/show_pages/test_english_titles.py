import tests  # noqa: F401  isort: skip

import datetime
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import mongomock

from app.lib import meta_providers
from app.routes.catalog.discovery import builder as discovery_builder
from app.routes.catalog.discovery.constants import build_anilist_discovery_queries
from app.routes.catalog.formatting import format_catalog_metas, format_catalog_metas_async, get_kitsu_title
from app.routes.meta.stremio import map_kitsu_to_stremio
from app.services import english_titles
from app.services.recommendations import cache as rec_cache
from app.services.recommendations import fetchers as rec_fetchers


class TestEnglishTitleOverrides(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        english_titles._inflight.clear()

    def test_show_page_prefers_anilist_english_title_for_english_only(self):
        kitsu = {
            "data": {
                "id": "45597",
                "type": "anime",
                "attributes": {
                    "canonicalTitle": "Suzume no Tojimari",
                    "titles": {
                        "en": "Sparrow's Door Tightening",
                        "en_jp": "Suzume no Tojimari",
                        "ja_jp": "すずめの戸締まり",
                    },
                    "subtype": "movie",
                    "episodeCount": 1,
                },
            }
        }
        anizp = {"titles": {"en": "Suzume (2022)", "ja": "すずめの戸締まり"}}

        m_en = map_kitsu_to_stremio(kitsu, "kitsu:45597", anizp_data=anizp, title_language="english", english_title="Suzume")
        self.assertEqual(m_en["name"], "Suzume")

        # AniZip's own English label is never used; without an AniList title, Kitsu's English title stays.
        m_fallback = map_kitsu_to_stremio(kitsu, "kitsu:45597", anizp_data=anizp, title_language="english")
        self.assertEqual(m_fallback["name"], "Sparrow's Door Tightening")

        m_romaji = map_kitsu_to_stremio(kitsu, "kitsu:45597", anizp_data=anizp, title_language="romaji", english_title="Suzume")
        self.assertEqual(m_romaji["name"], "Suzume no Tojimari")

        m_jp = map_kitsu_to_stremio(kitsu, "kitsu:45597", anizp_data=anizp, title_language="japanese", english_title="Suzume")
        self.assertEqual(m_jp["name"], "すずめの戸締まり")

    def test_episode_titles_replace_anizip_backticks(self):
        kitsu = {"data": {"id": "12", "type": "anime", "attributes": {
            "canonicalTitle": "One Piece", "titles": {"en": "One Piece"}, "subtype": "tv", "episodeCount": 1}}}
        anizp = {"episodes": {"1": {"episode": "1", "episodeNumber": 1, "title": {"en": "I`m Luffy!"}}}}
        meta = map_kitsu_to_stremio(kitsu, "kitsu:12", anizp_data=anizp, title_language="english")
        titles = [video["title"] for video in meta["videos"]]
        self.assertTrue(titles and all("`" not in title for title in titles), titles)
        self.assertIn("I\u2019m Luffy!", titles)

    def test_get_kitsu_title_prefers_map_when_english(self):
        attrs = {
            "canonicalTitle": "Suzume no Tojimari",
            "titles": {"en": "Sparrow's Door Tightening", "en_jp": "Suzume no Tojimari", "ja_jp": "すずめの戸締まり"},
        }
        self.assertEqual(get_kitsu_title(attrs, "english", kitsu_id="45597", english_titles={"45597": "Suzume"}), "Suzume")
        self.assertEqual(get_kitsu_title(attrs, "english", kitsu_id="999", english_titles={"45597": "Suzume"}), "Sparrow's Door Tightening")
        self.assertEqual(get_kitsu_title(attrs, "romaji", kitsu_id="45597", english_titles={"45597": "Suzume"}), "Suzume no Tojimari")
        self.assertEqual(get_kitsu_title(attrs, "japanese", kitsu_id="45597", english_titles={"45597": "Suzume"}), "すずめの戸締まり")

    async def test_format_catalog_metas_uses_cache_and_warms_missing(self):
        db = mongomock.MongoClient()["anisync_en_title_test"]
        now = datetime.datetime.now(datetime.UTC)
        db.english_title_cache.insert_one({"_id": "45597", "title": "Suzume", "expires_at": now + datetime.timedelta(days=5)})

        metas = [
            {
                "id": "kitsu:45597",
                "kitsu_id": "45597",
                "type": "movie",
                "name": "Sparrow's Door Tightening",
                "title_obj": {"canonicalTitle": "Suzume no Tojimari", "titles": {"en": "Sparrow's Door Tightening"}},
                "poster": "https://img/45597.jpg",
            },
            {
                "id": "kitsu:777",
                "kitsu_id": "777",
                "type": "series",
                "name": "Original Kitsu En",
                "title_obj": {"canonicalTitle": "Orig", "titles": {"en": "Original Kitsu En"}},
                "poster": "https://img/777.jpg",
            },
        ]
        scheduled = []
        with (
            patch("app.services.db.db", db),
            patch.object(english_titles, "db", db),
            patch.object(meta_providers, "enrich_catalog_metas_artwork", return_value={}),
            patch.object(meta_providers, "_schedule_bg", side_effect=lambda fn: scheduled.append(fn)),
            patch.object(english_titles, "bg_warm_english_titles", MagicMock()) as warm_mock,
        ):
            formatted = await format_catalog_metas_async(
                metas,
                {"uid": "u1", "title_language": "english", "hide_nsfw": False, "poster_provider": "none"},
                "anime",
                "anisync_search",
            )

        self.assertEqual(formatted[0]["name"], "Suzume")
        self.assertEqual(formatted[1]["name"], "Original Kitsu En")
        self.assertEqual(len(scheduled), 1)
        scheduled[0]()
        warm_mock.assert_called_once_with(["777"])

    async def test_bg_warm_english_titles_batches_anilist_and_caches_result(self):
        db = mongomock.MongoClient()["anisync_en_warm_test"]
        db.fribb_mappings.insert_many([
            {"kitsu_id": 45597, "anilist_id": 140960},
            {"kitsu_id": 777, "anilist_id": 7770},
        ])
        fake_gql = AsyncMock(
            return_value={
                "data": {
                    "Page": {
                        "media": [
                            {"id": 140960, "title": {"english": "Suzume"}},
                            {"id": 7770, "title": {"english": None}},
                        ]
                    }
                }
            }
        )
        with (
            patch.object(english_titles, "db", db),
            patch("app.api.anilist._gql", fake_gql),
        ):
            await english_titles.bg_warm_english_titles(["45597", "777", "888"])
            cached = english_titles.read_english_titles_cache(["45597", "777", "888"])

        self.assertEqual(cached["45597"], "Suzume")
        self.assertIsNone(cached["777"])
        self.assertIsNone(cached["888"])
        fake_gql.assert_awaited_once()


class TestEnglishTitleTidy(unittest.TestCase):
    def test_backtick_apostrophe_is_fixed(self):
        from app.services.english_titles import tidy_english_title

        self.assertEqual(tidy_english_title(" Frieren: Beyond Journey`s End "), "Frieren: Beyond Journey’s End")
        self.assertEqual(tidy_english_title(None), "")
        self.assertEqual(tidy_english_title("Suzume"), "Suzume")


class TestJapaneseTitles(unittest.IsolatedAsyncioTestCase):

    async def test_japanese_native_titles_in_discovery_and_recs(self):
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
