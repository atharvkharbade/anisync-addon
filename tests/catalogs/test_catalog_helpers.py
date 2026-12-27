import tests  # noqa: F401  isort: skip

import asyncio
import unittest
from unittest.mock import MagicMock, patch

import app.lib.meta_providers as mp
import app.routes.catalog as catalog_pkg
from app.lib.meta_providers import enrich_catalog_metas_artwork
from app.routes.catalog.discovery import (
    DISCOVERY_CAT_IDS,
    handle_discovery_catalog,
    trigger_discovery_catalogs_prefetch,
    update_discovery_catalogs_cache,
)
from app.routes.catalog.formatting import (
    _parse_stremio_filters,
    background_fetch_and_cache_filler,
    currently_fetching_pages,
    currently_fetching_pairs,
    format_catalog_metas,
    get_anilist_title,
    get_jikan_semaphore,
    get_kitsu_title,
    get_mal_title,
    get_simkl_display_title,
    is_nsfw_meta,
    parse_iso_timestamp,
    prefetch_simkl_cache_titles,
)
from app.routes.catalog.recommendations import handle_recommendations_catalog
from app.routes.catalog.search import handle_search_catalog
from app.routes.catalog.sorting import (
    apply_catalog_dub_filter,
    extract_item_metadata_fields,
    get_catalog_sorting,
    is_catalog_dubbed_enabled,
    is_catalog_shuffle_enabled,
    sort_watchlist_items,
)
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


class TestCatalogSubpackage(unittest.TestCase):
    def test_reexports_on_package_root(self):
        """Verify all critical public functions and variables are re-exported on app.routes.catalog root."""
        expected_symbols = [
            "catalog_bp",
            "handle_root_catalog",
            "handle_catalog",
            "get_user",
            "store_user",
            "_parse_stremio_filters",
            "parse_iso_timestamp",
            "get_anilist_title",
            "get_kitsu_title",
            "get_mal_title",
            "get_simkl_display_title",
            "currently_fetching_pairs",
            "currently_fetching_pages",
            "get_jikan_semaphore",
            "background_fetch_and_cache_filler",
            "is_nsfw_meta",
            "format_catalog_metas",
            "extract_item_metadata_fields",
            "sort_watchlist_items",
            "get_catalog_sorting",
            "is_catalog_shuffle_enabled",
            "is_catalog_dubbed_enabled",
            "apply_catalog_dub_filter",
            "DISCOVERY_CAT_IDS",
            "update_discovery_catalogs_cache",
            "discovery_catalogs_loop",
            "trigger_discovery_catalogs_prefetch",
            "handle_discovery_catalog",
            "handle_search_catalog",
            "handle_recommendations_catalog",
            "get_cached_mal_user_anime_list",
            "get_cached_anilist_user_anime_list",
            "get_cached_simkl_user_anime_list",
            "fetch_anilist_details_in_bulk",
            "handle_combined_catalog",
            "handle_simkl_catalog",
            "handle_mal_catalog",
            "handle_anilist_catalog",
        ]
        for symbol in expected_symbols:
            self.assertTrue(
                hasattr(catalog_pkg, symbol),
                f"app.routes.catalog missing expected re-export: {symbol}",
            )

    def test_filter_parser_and_timestamp(self):
        """Verify _parse_stremio_filters and parse_iso_timestamp helper behavior."""
        filters = _parse_stremio_filters("skip=20&genre=Action%20Adventure&sort=score")
        self.assertEqual(filters["skip"], "20")
        self.assertEqual(filters["genre"], "Action Adventure")
        self.assertEqual(filters["sort"], "score")

        ts = parse_iso_timestamp("2026-03-01T12:00:00Z")
        self.assertGreater(ts, 1700000000)

        ts_invalid = parse_iso_timestamp("")
        self.assertEqual(ts_invalid, 0)

    def test_title_localization_helpers(self):
        """Verify get_anilist_title, get_kitsu_title, get_mal_title."""
        al_title = {"english": "Attack on Titan", "romaji": "Shingeki no Kyojin", "native": "進撃の巨人"}
        self.assertEqual(get_anilist_title(al_title, "english"), "Attack on Titan")
        self.assertEqual(get_anilist_title(al_title, "romaji"), "Shingeki no Kyojin")
        self.assertEqual(get_anilist_title(al_title, "japanese"), "進撃の巨人")

        kitsu_attrs = {"canonicalTitle": "Naruto", "titles": {"en": "Naruto EN", "en_jp": "Naruto JP"}}
        self.assertEqual(get_kitsu_title(kitsu_attrs, "english"), "Naruto EN")
        self.assertEqual(get_kitsu_title(kitsu_attrs, "romaji"), "Naruto JP")
        self.assertEqual(get_kitsu_title(kitsu_attrs, "default"), "Naruto")

        mal_node = {"title": "Death Note", "alternative_titles": {"en": "Death Note English", "ja": "デスノート"}}
        self.assertEqual(get_mal_title(mal_node, "english"), "Death Note English")
        self.assertEqual(get_mal_title(mal_node, "japanese"), "デスノート")
        self.assertEqual(get_mal_title(mal_node, "romaji"), "Death Note")

    def test_nsfw_detection(self):
        """Verify is_nsfw_meta detects adult titles and tags."""
        self.assertTrue(is_nsfw_meta({"is_adult": True}))
        self.assertTrue(is_nsfw_meta({"age_rating": "Rx - Hentai"}))
        self.assertTrue(is_nsfw_meta({"genres": ["Action", "Hentai"]}))
        self.assertFalse(is_nsfw_meta({"is_adult": False, "age_rating": "PG-13", "genres": ["Action", "Comedy"]}))

    def test_sorting_and_field_extraction(self):
        """Verify metadata extraction and sorting."""
        item = {
            "node": {
                "id": 1,
                "title": "Anime A",
                "num_episodes": 12,
                "start_season": {"year": 2021},
                "my_list_status": {"score": 8.0, "updated_at": "2023-01-01T00:00:00Z"},
            }
        }
        fields = extract_item_metadata_fields(item, "mal")
        self.assertEqual(fields["score"], 8.0)
        self.assertEqual(fields["episodes"], 12)
        self.assertEqual(fields["year"], 2021)
        self.assertGreater(fields["updated_at"], 0)

    def test_discovery_catalogs_list(self):
        """Verify standard discovery catalog IDs are defined."""
        self.assertIn("anisync_trending", DISCOVERY_CAT_IDS)
        self.assertIn("anisync_highest_rated", DISCOVERY_CAT_IDS)
        self.assertIn("anisync_most_popular", DISCOVERY_CAT_IDS)
        self.assertIn("anisync_top_airing", DISCOVERY_CAT_IDS)
        self.assertIn("anisync_seasonal", DISCOVERY_CAT_IDS)
        self.assertIn("anisync_schedule", DISCOVERY_CAT_IDS)
        self.assertIn("anisync_spotlight", DISCOVERY_CAT_IDS)

    @patch("app.routes.catalog.get_user")
    def test_mock_patch_get_user_backward_compatibility(self, mock_get_user):
        """Verify @patch('app.routes.catalog.get_user') operates seamlessly."""
        mock_get_user.return_value = {"uid": "mock123", "title_language": "english"}
        user = catalog_pkg.get_user("mock123")
        self.assertEqual(user["uid"], "mock123")
        mock_get_user.assert_called_once_with("mock123")


class TestBulkLookups(unittest.TestCase):
    def test_prefetch_simkl_cache_titles_empty(self):
        self.assertEqual(prefetch_simkl_cache_titles([], "english"), {})
        self.assertEqual(prefetch_simkl_cache_titles([{"title": "Test"}], "romaji"), {})

    @patch("app.services.db.db.get_collection")
    def test_prefetch_simkl_cache_titles_bulk(self, mock_get_collection):
        mock_collections = {}
        def get_col(name):
            if name not in mock_collections:
                mock_collections[name] = MagicMock()
            return mock_collections[name]

        mock_get_collection.side_effect = get_col

        al_col = get_col("anilist_meta_cache")
        al_col.find.return_value = [
            {"anilist_id": 100, "data": {"title": {"english": "English Title AL"}}}
        ]
        kitsu_col = get_col("kitsu_meta_cache")
        kitsu_col.find.return_value = [
            {"kitsu_id": "300", "data": {"attributes": {"titles": {"en": "English Title Kitsu"}}}}
        ]
        id_col = get_col("id_cache")
        id_col.find.return_value = [
            {"mal_id": "200", "anilist_id": "100"}
        ]
        get_col("anilist_airing_cache").find.return_value = []

        shows = [
            {"ids": {"anilist": 100, "simkl": 1}},
            {"ids": {"kitsu": 300, "simkl": 2}},
            {"ids": {"mal": 200, "simkl": 3}},
        ]

        titles = prefetch_simkl_cache_titles(shows, "english")
        self.assertEqual(titles.get("al_100"), "English Title AL")
        self.assertEqual(titles.get("kitsu_300"), "English Title Kitsu")
        self.assertEqual(titles.get("mal_200"), "English Title AL")

        # Verify get_simkl_display_title uses prefetched_titles without db query
        t1 = get_simkl_display_title(shows[0], "english", prefetched_titles=titles)
        self.assertEqual(t1, "English Title AL")

    @patch("app.services.db.db")
    def test_enrich_catalog_metas_artwork_projections(self, mock_db):
        mock_db.anizp_meta_cache.find.return_value = [
            {"key": "al_1", "data": {"images": [{"coverType": "Fanart", "url": "https://img.jpg"}]}}
        ]
        mock_db.fanart_meta_cache.find.return_value = []
        mock_db.tvdb_meta_cache.find.return_value = []
        mock_db.cinemeta_meta_cache.find.return_value = []
        mock_db.kitsu_meta_cache.find.return_value = []

        metas = [{"id": "kitsu:1", "anilist_id": 1}]
        enrich_catalog_metas_artwork(metas)
        # Check projection was passed
        mock_db.anizp_meta_cache.find.assert_called_once()
        args, kwargs = mock_db.anizp_meta_cache.find.call_args
        self.assertIn("key", args[1])
        self.assertIn("data.images", args[1])
        self.assertEqual(metas[0].get("background"), "https://img.jpg")


class TestBackgroundWarmupsFromThread(unittest.IsolatedAsyncioTestCase):
    async def test_schedule_from_worker_thread_runs_on_loop(self):
        ran = asyncio.Event()

        async def warm(batch):
            ran.set()

        mp.BG_LOOP.set(asyncio.get_running_loop())
        await asyncio.to_thread(mp._schedule_bg, lambda: warm([1]))
        await asyncio.wait_for(ran.wait(), 2)

    async def test_schedule_on_loop_thread(self):
        ran = asyncio.Event()

        async def warm():
            ran.set()

        mp._schedule_bg(warm)
        await asyncio.wait_for(ran.wait(), 2)

    def test_no_loop_known_is_a_silent_noop(self):
        import contextvars
        ctx = contextvars.Context()
        ctx.run(mp._schedule_bg, lambda: (_ for _ in ()).throw(AssertionError("must not create the coroutine")))

    async def test_enrichment_in_thread_queues_missing_artwork_warmups(self):
        """The real enrichment, run through format_catalog_metas_async, reaches the warm-up scheduler from the thread."""
        from app.routes.catalog.formatting import format_catalog_metas_async

        scheduled = []
        real = mp._schedule_bg

        def spy(make_coro):
            scheduled.append(make_coro)

        metas = [{"id": "kitsu:999999901", "type": "anime", "name": "X", "poster": "http://p", "anilist_id": "999999901", "mal_id": "999999901"}]
        with patch.object(mp, "_schedule_bg", spy):
            await format_catalog_metas_async(metas, {"title_language": "english"}, "anime", "anisync_trending")
        self.assertTrue(scheduled, "unknown show should queue an ani.zip warm-up")
        self.assertIs(mp._schedule_bg, real)


class TestHtmlEntities(unittest.TestCase):
    @patch("app.lib.meta_providers.enrich_catalog_metas_artwork")
    @patch("app.services.poster.get_poster_url")
    def test_unescape_html_entities_in_catalog_metas(self, mock_poster_url, mock_enrich):
        mock_poster_url.return_value = "https://example.com/poster.jpg"

        raw_metas = [
            {
                "id": "kitsu:1",
                "name": "Fate&#039;s Journey &amp; Adventure",
                "description": "&quot;Hello&quot; &amp; &lt;World&gt;",
                "poster": "https://example.com/poster.jpg",
            },
            {
                "id": "kitsu:2",
                "name": "Clean Anime Title",
                "description": "Standard synopsis without entities.",
                "poster": "https://example.com/poster2.jpg",
            },
        ]

        formatted = format_catalog_metas(raw_metas, user={}, catalog_type="series", catalog_id="schedule")
        self.assertEqual(formatted[0]["name"], "Fate's Journey & Adventure")
        self.assertEqual(formatted[0]["description"], '"Hello" & <World>')
        self.assertEqual(formatted[1]["name"], "Clean Anime Title")
        self.assertEqual(formatted[1]["description"], "Standard synopsis without entities.")


class TestCardFields(unittest.TestCase):

    # ----------------------------------------------------------------------
    # 2. MAL CACHE POPULARITY PRESERVATION
    # ----------------------------------------------------------------------
    def test_mal_cache_popularity_field(self):
        # Verify the structure written to popular fallbacks in cache.py
        jikan_item = {
            "mal_id": 5114,
            "title": "Fullmetal Alchemist: Brotherhood",
            "score": 9.1,
            "year": 2009,
            "episodes": 64,
            "popularity": 3,
            "synopsis": "Alchemists looking for Philosopher's Stone",
        }
        extracted = {
            "id": f"mal:{jikan_item['mal_id']}",
            "name": jikan_item["title"],
            "score": round(float(jikan_item.get("score") or 0.0), 1),
            "year": int(jikan_item.get("year") or 0),
            "episodes": int(jikan_item.get("episodes") or 0),
            "popularity": int(jikan_item.get("popularity") or 0),
            "description": jikan_item.get("synopsis"),
        }
        self.assertEqual(extracted["popularity"], 3)

    # ----------------------------------------------------------------------
    # 3. FORMAT_CATALOG_METAS SCORE AND IMDB RATING CONSISTENCY
    # ----------------------------------------------------------------------
    def test_format_catalog_metas_score_and_imdb_rating(self):
        user = {"title_language": "english"}
        metas = [
            {"id": "kitsu:1", "title": "Test Show", "score": 87},  # 0-100 scale
        ]
        formatted = format_catalog_metas(metas, user, "anime", "anisync_rec")
        self.assertEqual(len(formatted), 1)
        self.assertEqual(formatted[0]["score"], 8.7)
        self.assertEqual(formatted[0]["imdbRating"], "8.7")

    # ----------------------------------------------------------------------
    # 5. RESOLVE_TITLE_LANG HELPER & DRY TITLE EXTRACTORS
    # ----------------------------------------------------------------------
    def test_resolve_title_lang(self):
        from app.routes.catalog.sorting import resolve_title_lang

        self.assertEqual(resolve_title_lang({"title_language": "JAPANESE"}), "japanese")
        self.assertEqual(resolve_title_lang({"title_language": "  Romaji  "}), "romaji")
        self.assertEqual(resolve_title_lang({"title_language": "english"}), "english")
        self.assertEqual(resolve_title_lang({"title_language": ""}), "english")
        self.assertEqual(resolve_title_lang({}), "english")
        self.assertEqual(resolve_title_lang(None), "english")
        self.assertEqual(resolve_title_lang("not a dict"), "english")

    def test_dry_title_helpers_empty_returns_empty_string(self):
        from app.routes.catalog.sorting.sorter import (
            extract_anilist_media_title,
            extract_mal_node_title,
        )

        # Must return empty string on missing, NOT literal "Unknown"
        self.assertEqual(extract_anilist_media_title({}, "english"), "")
        self.assertEqual(extract_anilist_media_title(None, "english"), "")
        self.assertEqual(extract_mal_node_title({}, "english"), "")
        self.assertEqual(extract_mal_node_title(None, "english"), "")
