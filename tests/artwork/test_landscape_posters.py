import tests  # noqa: F401  isort: skip

import datetime
import io
import unittest
import urllib.parse
from unittest.mock import AsyncMock, MagicMock, patch

import mongomock
from PIL import Image

from app.lib import meta_providers
from app.routes.catalog import format_catalog_metas
from app.routes.poster import _render_modified_poster_sync
from app.services import tmdb_images
from config import Config


def create_dummy_image(width: int, height: int, color=(40, 40, 60)) -> bytes:
    img = Image.new("RGB", (width, height), color)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=90)
    buf.seek(0)
    return buf.read()


class TestLandscapePosterBadges(unittest.TestCase):
    def test_classic_landscape_rendering(self):
        """Verify Classic design renders cleanly on a 16:9 widescreen landscape banner."""
        raw_bytes = create_dummy_image(1280, 720, color=(35, 45, 70))

        # Render Classic landscape badge with all 3 trackers
        out_bytes = _render_modified_poster_sync(raw_bytes, tracker="mal+anilist+simkl", badge_style="classic", shape="landscape")
        assert isinstance(out_bytes, bytes)
        assert len(out_bytes) > 0

        # Load output and inspect dimensions & bottom bar color
        res_img = Image.open(io.BytesIO(out_bytes))
        assert res_img.size == (1280, 720)

        # Bottom edge pixel should be solid black (0, 0, 0) from the classic bar
        bottom_pixel = res_img.getpixel((640, 715))
        assert bottom_pixel[0] < 5 and bottom_pixel[1] < 5 and bottom_pixel[2] < 5, f"Expected black bar, got {bottom_pixel}"

    def test_modern_landscape_rendering(self):
        """Verify Modern design renders with liquid glass top and bottom badges on a 16:9 image."""
        raw_bytes = create_dummy_image(1280, 720, color=(45, 65, 105))

        # Render Modern landscape badge
        out_bytes = _render_modified_poster_sync(raw_bytes, tracker="mal+anilist+simkl", badge_style="modern", shape="landscape")
        assert isinstance(out_bytes, bytes)
        assert len(out_bytes) > 0

        res_img = Image.open(io.BytesIO(out_bytes))
        assert res_img.size == (1280, 720)

    def test_auto_detection_landscape_aspect_ratio(self):
        """Verify that images with width/height >= 1.25 are automatically treated as landscape even without shape='landscape'."""
        raw_bytes = create_dummy_image(1920, 1080)

        out_bytes = _render_modified_poster_sync(raw_bytes, tracker="anilist", badge_style="classic")
        res_img = Image.open(io.BytesIO(out_bytes))
        assert res_img.size == (1920, 1080)

        # Bottom edge should have classic bar
        bottom_pixel = res_img.getpixel((960, 1070))
        assert bottom_pixel[0] < 5 and bottom_pixel[1] < 5 and bottom_pixel[2] < 5

    def test_portrait_backward_compatibility(self):
        """Verify portrait 2:3 posters continue to render using portrait scaling and layout."""
        raw_bytes = create_dummy_image(300, 450)

        out_classic = _render_modified_poster_sync(raw_bytes, tracker="mal", badge_style="classic", shape="poster")
        img_classic = Image.open(io.BytesIO(out_classic))
        assert img_classic.size == (300, 450)

        out_modern = _render_modified_poster_sync(raw_bytes, tracker="simkl", badge_style="modern", shape="poster")
        img_modern = Image.open(io.BytesIO(out_modern))
        # Small posters are enlarged so the badge text stays sharp.
        assert img_modern.size == (450, 675)

    def test_format_catalog_metas_landscape_badging(self):
        """Verify that format_catalog_metas generates a landscape badged URL when catalog shape is landscape and item has new episode."""
        user = {
            "catalog_shapes": {"watchlist_watching": "landscape"},
            "badge_style": "modern"
        }

        dummy_metas = [
            {
                "id": "kitsu:99988877",
                "name": "Frieren",
                "poster": "https://anisync.example.com/user123/poster/1234_m_22.jpg?url=https%3A%2F%2Fcover.jpg&badge=new&tracker=mal&style=modern",
                "background": "https://banner.example.com/frieren_banner.jpg"
            },
            {
                "id": "kitsu:5678",
                "name": "One Piece",
                "poster": "https://cover.example.com/onepiece_cover.jpg",
                "background": "https://banner.example.com/onepiece_banner.jpg"
            }
        ]

        formatted = format_catalog_metas(dummy_metas, user, "anime", "watchlist_watching")
        assert len(formatted) == 2

        # Item 1 has badge=new -> poster should be transformed into landscape badge URL with banner image
        item1 = formatted[0]
        assert item1["posterShape"] == "landscape"
        assert "/poster/" in item1["poster"]
        assert "badge=new" in item1["poster"]
        assert "shape=landscape" in item1["poster"]
        assert "v=hd_land_v2" in item1["poster"] or "v=hd_land_v3" in item1["poster"]
        assert urllib.parse.quote_plus("https://banner.example.com/frieren_banner.jpg") in item1["poster"] or "https%3A%2F%2Fbanner.example.com%2Ffrieren_banner.jpg" in item1["poster"]

        # Item 2 does not have badge=new -> poster should simply be the clean background banner
        item2 = formatted[1]
        assert item2["posterShape"] == "landscape"
        assert item2["poster"] == "https://banner.example.com/onepiece_banner.jpg"

    def test_art_provider_bypassed_for_new_episodes(self):
        """Verify that when an item has a new episode badge, external art providers (RPDB, TOP Posters, Custom)
        are bypassed and the clean anime poster is used as the badge canvas, while non-badged items use RPDB."""
        user = {
            "poster_provider": "rpdb",
            "rpdb_api_key": "t2-valid-key",
            "badge_style": "modern",
        }

        dummy_metas = [
            {
                "id": "kitsu:1234",
                "name": "Bleach: Thousand-Year Blood War",
                "poster": "https://anisync.example.com/user123/poster/1234_m_22.jpg?url=https%3A%2F%2Fcover_clean.jpg&badge=new&tracker=mal&style=modern",
                "background": "https://banner.example.com/bleach_banner.jpg",
                "imdb_id": "tt14986406",
            },
            {
                "id": "kitsu:5678",
                "name": "Death Note",
                "poster": "https://cover.example.com/deathnote_clean.jpg",
                "background": "https://banner.example.com/deathnote_banner.jpg",
                "imdb_id": "tt0877057",
            },
        ]

        formatted = format_catalog_metas(dummy_metas, user, "anime", "mal_watching")
        assert len(formatted) == 2

        # Item 1 (New Episode) must keep the clean poster canvas in its badge URL, bypassing RPDB
        item1 = formatted[0]
        assert item1["is_badge"] is True
        assert "badge=new" in item1["poster"]
        assert "https%3A%2F%2Fcover_clean.jpg" in item1["poster"] or "https://cover_clean.jpg" in item1["poster"]
        assert "ratingposterdb.com" not in item1["poster"]

        # Item 2 (Regular, no badge) uses RPDB
        item2 = formatted[1]
        assert item2["is_badge"] is False
        assert "ratingposterdb.com" in item2["poster"]

    def test_portrait_row_keeps_a_clean_background(self):
        """In a portrait row only the poster gets the badge; the landscape version has it too."""
        user = {
            "catalog_shapes": {},  # Default portrait
            "badge_style": "modern",
        }

        dummy_metas = [
            {
                "id": "kitsu:99988866",
                "name": "THE GHOST IN THE SHELL",
                "poster": "https://anisync.example.com/user123/poster/1234_m_22.jpg?url=https%3A%2F%2Fgits_poster.jpg&badge=new&tracker=mal+anilist+simkl&style=modern",
                "background": "https://artworks.thetvdb.com/banners/v4/series/1234/backgrounds/gits_bg.jpg",
            },
            {
                "id": "kitsu:5678",
                "name": "Cowboy Bebop",
                "poster": "https://cover.example.com/bebop_cover.jpg",
                "background": "https://artworks.thetvdb.com/banners/v4/series/5678/backgrounds/bebop_bg.jpg",
            },
        ]

        formatted = format_catalog_metas(dummy_metas, user, "anime", "comb_watching")
        assert len(formatted) == 2

        item1 = formatted[0]
        # In portrait mode, poster remains 2:3 vertical badge for Stremio / portrait Nuvio
        assert item1["posterShape"] == "poster"
        assert "/poster/" in item1["poster"]
        assert "gits_poster.jpg" in item1["poster"]

        assert item1["background"] == "https://artworks.thetvdb.com/banners/v4/series/1234/backgrounds/gits_bg.jpg"
        for part in ("/poster/", "badge=new", "shape=landscape", "gits_bg.jpg", "v=hd_land_v3"):
            assert part in item1["landscape_poster"]

        # Non-badged item background remains the clean backdrop
        item2 = formatted[1]
        assert item2["posterShape"] == "poster"
        assert item2["background"] == "https://artworks.thetvdb.com/banners/v4/series/5678/backgrounds/bebop_bg.jpg"


class TestSequelTmdbBackdrops(unittest.TestCase):
    def test_ranking_filters_small_and_prefers_textless(self):
        urls = tmdb_images.rank_tmdb_backdrops([
            {"path": "/small.jpg", "width": 780, "lang": None, "votes": 10.0},
            {"path": "/en_high.jpg", "width": 1920, "lang": "en", "votes": 9.5},
            {"path": "/textless_low.jpg", "width": 1280, "lang": None, "votes": 7.0},
            {"path": "/textless_xx.jpg", "width": 1920, "lang": "xx", "votes": 8.5},
        ])
        self.assertEqual(
            urls,
            [
                "https://image.tmdb.org/t/p/w1280/textless_xx.jpg",
                "https://image.tmdb.org/t/p/w1280/textless_low.jpg",
                "https://image.tmdb.org/t/p/w1280/en_high.jpg",
            ],
        )

    def test_sequel_cache_hit_skips_disallow_and_spreads_seasons_over_3_backdrops(self):
        client = mongomock.MongoClient()
        db = client["anisync_test"]
        now = datetime.datetime.now(datetime.UTC)
        db.fribb_mappings.insert_many([
            {"kitsu_id": 102, "mal_id": 202, "anilist_id": 302, "tvdb_id": 50, "tvdb_season": 2, "tmdb_tv_id": 900},
            {"kitsu_id": 104, "mal_id": 204, "anilist_id": 304, "tvdb_id": 50, "tvdb_season": 4, "tmdb_tv_id": 900},
            {"kitsu_id": 105, "mal_id": 205, "anilist_id": 305, "tvdb_id": 50, "tvdb_season": 5, "tmdb_tv_id": 900},
        ])
        # Cached AniZip episode-1 still should NOT be picked because TMDB cache hits
        db.anizp_meta_cache.insert_one({"key": "al_302", "data": {"episodes": {"1": {"image": "https://img/ep1_blurry.jpg"}}}})
        db.tmdb_images_cache.insert_one({
            "_id": "tv:900",
            "backdrops": [
                {"path": "/s1_poster_dup.jpg", "width": 1920, "lang": None, "votes": 10.0},
                {"path": "/b1.jpg", "width": 1920, "lang": None, "votes": 9.0},
                {"path": "/b2.jpg", "width": 1920, "lang": None, "votes": 8.0},
                {"path": "/b3.jpg", "width": 1920, "lang": None, "votes": 7.0},
            ],
            "expires_at": now + datetime.timedelta(days=10),
        })
        disallow_s1 = "https://image.tmdb.org/t/p/w1280/s1_poster_dup.jpg"
        metas = [
            {"id": "kitsu:102", "kitsu_id": "102", "mal_id": "202", "anilist_id": "302", "type": "series", "poster": disallow_s1},
            {"id": "kitsu:104", "kitsu_id": "104", "mal_id": "204", "anilist_id": "304", "type": "series", "poster": disallow_s1},
            {"id": "kitsu:105", "kitsu_id": "105", "mal_id": "205", "anilist_id": "305", "type": "series", "poster": disallow_s1},
        ]
        scheduled = []
        with (
            patch("app.services.db.db", db),
            patch.object(Config, "FANART_API_KEY", ""),
            patch.object(tmdb_images, "db", db),
            patch.object(tmdb_images, "has_credentials", return_value=True),
            patch.object(tmdb_images, "bg_warm_tmdb_images", AsyncMock()) as tmdb_warm,
            patch.object(meta_providers, "_schedule_bg", side_effect=lambda fn: scheduled.append(fn)),
        ):
            overrides = meta_providers.enrich_catalog_metas_artwork(metas, {"meta_backdrop_provider": "cinemeta"}, landscape=True)
            for fn in scheduled:
                if callable(fn):
                    fn().close()

        # unused = [b1, b2, b3]; s2 -> (2-1)%3=1 -> b2, s4 -> (4-1)%3=0 -> b1, s5 -> (5-1)%3=1 -> b2
        self.assertEqual(overrides[0], "https://image.tmdb.org/t/p/w1280/b2.jpg")
        self.assertEqual(overrides[1], "https://image.tmdb.org/t/p/w1280/b1.jpg")
        self.assertEqual(overrides[2], "https://image.tmdb.org/t/p/w1280/b2.jpg")
        self.assertNotIn(disallow_s1, overrides.values())
        tmdb_warm.assert_not_called()

    def test_cache_miss_uses_episode_still_and_schedules_callable_warm_and_respects_no_creds(self):
        client = mongomock.MongoClient()
        db = client["anisync_test"]
        db.fribb_mappings.insert_one({"kitsu_id": 102, "mal_id": 202, "anilist_id": 302, "tvdb_id": 50, "tvdb_season": 2, "tmdb_tv_id": 901})
        db.anizp_meta_cache.insert_many([
            {"key": "al_302", "data": {"episodes": {"1": {"image": "https://img/ep1_still.jpg"}}}},
            {"key": "mal_202", "data": {"episodes": {"1": {"image": "https://img/ep1_still.jpg"}}}},
        ])
        metas = [{"id": "kitsu:102", "kitsu_id": "102", "mal_id": "202", "anilist_id": "302", "type": "series", "poster": "https://img/p.jpg"}]
        scheduled = []

        with (
            patch("app.services.db.db", db),
            patch.object(Config, "FANART_API_KEY", ""),
            patch.object(tmdb_images, "db", db),
            patch.object(tmdb_images, "has_credentials", return_value=True),
            patch.object(tmdb_images, "bg_warm_tmdb_images", MagicMock()) as tmdb_warm,
            patch.object(meta_providers, "_schedule_bg", side_effect=lambda fn: scheduled.append(fn)),
        ):
            overrides = meta_providers.enrich_catalog_metas_artwork(metas, {"meta_backdrop_provider": "cinemeta"}, landscape=True)

        self.assertEqual(overrides[0], "https://img/ep1_still.jpg")
        self.assertEqual(len(scheduled), 1)
        self.assertTrue(callable(scheduled[0]))
        scheduled[0]()
        tmdb_warm.assert_called_once_with(["901"])

        # No credentials: even if cache wasn't hit or present, no warm scheduled and episode-1 still returned
        scheduled.clear()
        with (
            patch("app.services.db.db", db),
            patch.object(Config, "FANART_API_KEY", ""),
            patch.object(tmdb_images, "db", db),
            patch.object(tmdb_images, "has_credentials", return_value=False),
            patch.object(meta_providers, "_schedule_bg", side_effect=lambda fn: scheduled.append(fn)),
        ):
            overrides_no_creds = meta_providers.enrich_catalog_metas_artwork(metas, {"meta_backdrop_provider": "cinemeta"}, landscape=True)
        self.assertEqual(overrides_no_creds[0], "https://img/ep1_still.jpg")
        self.assertEqual(scheduled, [])


class TestLandscapeProviders(unittest.IsolatedAsyncioTestCase):

    def test_landscape_catalog_keeps_provider_landscape_art_and_portrait_poster(self):
        items = [{
            "id": "kitsu:1",
            "kitsu_id": "1",
            "imdb_id": "tt0213338",
            "name": "Cowboy Bebop",
            "poster": "https://media.kitsu.app/poster.jpg",
            "background": "https://media.kitsu.app/banner.jpg",
        }]
        user_shape = {
            "poster_provider": "custom",
            "custom_poster_pattern": "https://img.example/{shape}/{imdb_id}.jpg",
            "catalog_configs": {"anisync_trending": {"shape": "landscape", "poster_art": True}},
        }
        with patch("app.lib.meta_providers.enrich_catalog_metas_artwork", return_value={}):
            out = format_catalog_metas(items, user_shape, "series", "anisync_trending")
        self.assertEqual(out[0]["posterShape"], "landscape")
        self.assertEqual(out[0]["poster"], "https://img.example/landscape/tt0213338.jpg")
        self.assertEqual(out[0]["landscape_poster"], "https://img.example/landscape/tt0213338.jpg")
        self.assertEqual(out[0]["portrait_poster"], "https://img.example/poster/tt0213338.jpg")

        # Pattern without {shape}/{endpoint} must still fall back to background banner on landscape rows
        user_no_shape = {
            "poster_provider": "custom",
            "custom_poster_pattern": "https://img.example/static/{imdb_id}.jpg",
            "catalog_configs": {"anisync_trending": {"shape": "landscape", "poster_art": True}},
        }
        with patch("app.lib.meta_providers.enrich_catalog_metas_artwork", return_value={}):
            out2 = format_catalog_metas(items, user_no_shape, "series", "anisync_trending")
        self.assertEqual(out2[0]["poster"], "https://media.kitsu.app/banner.jpg")

    def test_rpdb_landscape_art_only_for_tier_two_keys(self):
        items = [{
            "id": "kitsu:1", "kitsu_id": "1", "imdb_id": "tt0213338", "name": "Cowboy Bebop",
            "poster": "https://media.kitsu.app/poster.jpg", "background": "https://media.kitsu.app/banner.jpg",
        }]
        for key, expect_backdrop in (("t0-free-rpdb", False), ("t1-abc", False), ("t2-abc", True)):
            user = {
                "poster_provider": "rpdb", "rpdb_api_key": key, "rpdb_key_valid": True,
                "rpdb_key_last_checked": datetime.datetime.utcnow(),
                "catalog_configs": {"anisync_trending": {"shape": "landscape"}},
            }
            with patch("app.lib.meta_providers.enrich_catalog_metas_artwork", return_value={}):
                out = format_catalog_metas([dict(items[0])], user, "series", "anisync_trending")
            with self.subTest(key=key):
                if expect_backdrop:
                    self.assertIn("/backdrop-default/", out[0]["poster"])
                else:
                    self.assertEqual(out[0]["poster"], "https://media.kitsu.app/banner.jpg")

    def test_top_posters_keeps_banner_on_landscape_rows(self):
        item = {
            "id": "kitsu:1", "kitsu_id": "1", "imdb_id": "tt0213338", "name": "Cowboy Bebop",
            "poster": "https://media.kitsu.app/poster.jpg", "background": "https://media.kitsu.app/banner.jpg",
        }
        user = {
            "poster_provider": "top_poster", "top_poster_key": "TP-abc123", "top_key_valid": True,
            "catalog_configs": {"anisync_trending": {"shape": "landscape"}},
        }
        with patch("app.lib.meta_providers.enrich_catalog_metas_artwork", return_value={}):
            out = format_catalog_metas([item], user, "series", "anisync_trending")
        self.assertEqual(out[0]["poster"], "https://media.kitsu.app/banner.jpg")


_nuvio_snapshot_patches = []


def setUpModule():
    # Nuvio sync tests run without the saved watched-history copy (it lives in the database).
    from unittest.mock import patch as _patch

    for target, new in (
        ("app.services.nuvio_watched_push._load_snapshot", lambda *_a, **_k: None),
        ("app.services.nuvio_watched_push._save_snapshot", lambda *_a, **_k: None),
    ):
        patcher = _patch(target, new)
        patcher.start()
        _nuvio_snapshot_patches.append(patcher)


def tearDownModule():
    while _nuvio_snapshot_patches:
        _nuvio_snapshot_patches.pop().stop()
