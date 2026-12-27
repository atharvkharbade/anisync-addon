import tests  # noqa: F401  isort: skip

import io
import json
import time
import types
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import mongomock
from PIL import Image
from quart import Quart

from app.factory import create_app
from app.lib.art_patterns import is_safe_poster_key
from app.routes import meta as meta_routes
from app.routes.catalog.formatting import format_catalog_metas
from app.routes.catalog.watchlist import anilist as al_watchlist
from app.routes.catalog.watchlist import mal as mal_watchlist
from app.routes.catalog.watchlist import simkl as simkl_watchlist
from app.routes.catalog.watchlist.combined.formatter import format_combined_page_metas
from app.routes.poster import MAX_POSTER_IMAGE_BYTES
from app.routes.ui.config_form import handle_configure_form
from app.services.poster import (
    build_custom_poster_url,
    build_rpdb_poster_url,
    build_top_poster_url,
    get_poster_url,
    get_rpdb_poster_url,
    resolve_media_ids,
    validate_rpdb_api_key,
    validate_top_poster_api_key,
)
from app.services.poster import get_poster_url as facade_get_poster_url
from app.services.poster import get_rpdb_poster_url as facade_get_rpdb_poster_url
from app.services.poster import validate_rpdb_api_key as facade_validate_rpdb_api_key
from app.services.poster import validate_top_poster_api_key as facade_validate_top_poster_api_key


class TestPosterSubpackage(unittest.TestCase):
    def test_facade_equality(self):
        """Verify that poster_service facade perfectly mirrors app.services.poster."""
        self.assertIs(get_poster_url, facade_get_poster_url)
        self.assertIs(get_rpdb_poster_url, facade_get_rpdb_poster_url)
        self.assertIs(validate_rpdb_api_key, facade_validate_rpdb_api_key)
        self.assertIs(validate_top_poster_api_key, facade_validate_top_poster_api_key)
        self.assertIs(get_poster_url, get_rpdb_poster_url)

    def test_build_rpdb_poster_url(self):
        url = build_rpdb_poster_url(
            rpdb_key="t0-free-rpdb",
            media_type="series",
            shape="poster",
            imdb_id="tt1234567",
        )
        self.assertIn("api.ratingposterdb.com/t0-free-rpdb/imdb/poster-default/tt1234567.jpg", url)
        self.assertIn("fallback=true", url)

        # Landscape
        url_land = build_rpdb_poster_url(
            rpdb_key="t0-free-rpdb",
            media_type="series",
            shape="landscape",
            imdb_id="tt1234567",
        )
        self.assertIn("api.ratingposterdb.com/t0-free-rpdb/imdb/backdrop-default/tt1234567.jpg", url_land)

    def test_build_top_poster_url(self):
        url = build_top_poster_url(
            top_key="TP-key123",
            media_type="series",
            shape="poster",
            imdb_id="tt1234567",
        )
        self.assertEqual(url, "https://top-posters.com/TP-key123/imdb/poster-default/tt1234567.jpg")

        url_land = build_top_poster_url(
            top_key="TP-key123",
            media_type="movie",
            shape="landscape",
            tmdb_id="999",
        )
        self.assertEqual(url_land, "https://top-posters.com/TP-key123/tmdb/backdrop-default/movie-999.jpg")

    def test_build_custom_poster_url(self):
        pattern = "https://custom.art/{shape}/{endpoint}/{imdb_id}.jpg"
        url = build_custom_poster_url(
            custom_pattern=pattern,
            shape="landscape",
            fallback_poster="https://example.com/clean.jpg",
            imdb_id="tt1234567",
        )
        self.assertEqual(url, "https://custom.art/landscape/backdrop-default/tt1234567.jpg")

        # Landscape fallback when missing placeholder
        no_land_pattern = "https://custom.art/posters/{imdb_id}.jpg"
        url_fallback = build_custom_poster_url(
            custom_pattern=no_land_pattern,
            shape="landscape",
            fallback_poster="https://example.com/clean.jpg",
            imdb_id="tt1234567",
        )
        self.assertEqual(url_fallback, "https://example.com/clean.jpg")

    def test_get_poster_url_dispatch(self):
        user_rpdb = {
            "poster_provider": "rpdb",
            "rpdb_api_key": "t0-free-rpdb",
            "rpdb_key_valid": True,
        }
        url = get_poster_url(
            user=user_rpdb,
            media_type="series",
            imdb_id="tt1234567",
            fallback_poster="https://example.com/clean.jpg",
        )
        self.assertIn("api.ratingposterdb.com/t0-free-rpdb/imdb/poster-default/tt1234567.jpg", url)

        # Per-catalog override to clean
        clean_url = get_poster_url(
            user=user_rpdb,
            media_type="series",
            imdb_id="tt1234567",
            fallback_poster="https://example.com/clean.jpg",
            provider_override="clean",
        )
        self.assertEqual(clean_url, "https://example.com/clean.jpg")

    def test_framed_background_sync(self):
        import io

        from PIL import Image

        from app.routes.poster import _render_framed_background_sync

        # 1. Standard 16:9 image (aspect ratio <= 2.0) -> returns None
        img_16_9 = Image.new("RGB", (1920, 1080), (30, 40, 50))
        buf = io.BytesIO()
        img_16_9.save(buf, format="JPEG")
        res = _render_framed_background_sync(buf.getvalue())
        self.assertIsNone(res)

        # 2. Ultra-wide banner (aspect ratio 4.8) -> returns 1920x1080 framed canvas
        wide_banner = Image.new("RGB", (1920, 400), (45, 65, 85))
        buf_wide = io.BytesIO()
        wide_banner.save(buf_wide, format="JPEG")
        framed_bytes = _render_framed_background_sync(buf_wide.getvalue())
        self.assertIsNotNone(framed_bytes)
        framed_img = Image.open(io.BytesIO(framed_bytes))
        self.assertEqual(framed_img.size, (1920, 1080))

    def test_transparent_poster_compositing(self):
        import io

        from PIL import Image

        from app.routes.poster import _render_modified_poster_sync

        # PNG with alpha transparency
        img_rgba = Image.new("RGBA", (300, 450), (100, 150, 200, 0))
        buf = io.BytesIO()
        img_rgba.save(buf, format="PNG")
        out_bytes = _render_modified_poster_sync(buf.getvalue(), tracker="mal", badge_style="modern")
        self.assertIsInstance(out_bytes, bytes)
        self.assertGreater(len(out_bytes), 0)
        out_img = Image.open(io.BytesIO(out_bytes))
        self.assertEqual(out_img.mode, "RGB")
        # Modern badges upscale small posters to at least 450px wide, keeping the 2:3 shape.
        self.assertEqual(out_img.size, (450, 675))


class TestImageSizeLimit(unittest.IsolatedAsyncioTestCase):
    def test_pil_max_image_pixels_guard(self):
        """Verify Image.MAX_IMAGE_PIXELS is set to 25M pixels to guard against DoS."""
        self.assertLessEqual(Image.MAX_IMAGE_PIXELS, 25_000_000)


class TestBadgeUrls(unittest.IsolatedAsyncioTestCase):
    async def test_badge_poster_urls_omit_uid(self):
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


def _jpeg_bytes(w: int = 300, h: int = 450) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (w, h), (30, 80, 160)).save(buf, format="JPEG")
    return buf.getvalue()


class _FakeStreamResp:
    def __init__(self, status_code=200, headers=None, chunks=None, on_chunk=None):
        self.status_code = status_code
        self.headers = headers or {}
        self._chunks = chunks or []
        self._on_chunk = on_chunk

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def aiter_raw(self):
        for chunk in self._chunks:
            if self._on_chunk:
                self._on_chunk(chunk)
            yield chunk


class TestPosterSafety(unittest.IsolatedAsyncioTestCase):
    async def test_poster_and_background_redirect_ssrf_cap_and_valid(self):
        app = create_app()
        original = "https://media.kitsu.app/poster.jpg"
        wide_banner = "https://s4.anilist.co/file/banner.jpg"

        # 1. 302 redirect to metadata IP never requests the second URL
        seen_urls = []

        def _ssrf_stream(method, url, **kwargs):
            seen_urls.append(url)
            return _FakeStreamResp(302, {"location": "http://169.254.169.254/latest/meta-data/"})

        client = MagicMock(stream=MagicMock(side_effect=_ssrf_stream))
        async with app.test_client() as tc:
            with patch("app.routes.poster.get_client", return_value=client):
                r_poster = await tc.get(f"/badge/poster/1.jpg?url={original}&badge=new")
                r_bg = await tc.get(f"/badge/background/1.jpg?url={wide_banner}")
        self.assertEqual(r_poster.status_code, 302)
        self.assertEqual(r_poster.headers.get("Location"), original)
        self.assertEqual(r_bg.status_code, 302)
        self.assertEqual(r_bg.headers.get("Location"), wide_banner)
        self.assertEqual(seen_urls, [original, wide_banner])

        # 2. Body over 10 MB aborts reading early and redirects cleanly
        chunks_read = 0
        big_chunk = b"x" * (4 * 1024 * 1024)
        chunks = [big_chunk, big_chunk, big_chunk, big_chunk]  # 16 MB > 10 MB

        def _count_chunk(_c):
            nonlocal chunks_read
            chunks_read += 1

        cap_client = MagicMock(
            stream=MagicMock(
                side_effect=lambda *a, **k: _FakeStreamResp(200, {"content-encoding": "identity"}, chunks, _count_chunk)
            )
        )
        async with app.test_client() as tc:
            with patch("app.routes.poster.get_client", return_value=cap_client):
                r_big = await tc.get(f"/badge/poster/1.jpg?url={original}&badge=new")
        self.assertEqual(r_big.status_code, 302)
        self.assertEqual(r_big.headers.get("Location"), original)
        self.assertEqual(chunks_read, 3)  # Stopped at 12 MB (> MAX_POSTER_IMAGE_BYTES), did not read 4th chunk
        self.assertLess(chunks_read * len(big_chunk), len(chunks) * len(big_chunk))
        self.assertEqual(MAX_POSTER_IMAGE_BYTES, 10 * 1024 * 1024)

        # 3. Normal 200 images render as JPEG
        normal_poster = _jpeg_bytes(400, 600)
        wide_jpg = _jpeg_bytes(1200, 400)  # aspect 3.0 > 2.0 -> framed background renders JPEG

        def _ok_stream(method, url, **kwargs):
            data = wide_jpg if "banner" in url else normal_poster
            return _FakeStreamResp(200, {"content-encoding": "identity"}, [data])

        ok_client = MagicMock(stream=MagicMock(side_effect=_ok_stream))
        async with app.test_client() as tc:
            with patch("app.routes.poster.get_client", return_value=ok_client):
                rp = await tc.get(f"/badge/poster/1.jpg?url={original}&badge=new&tracker=anilist&style=modern")
                rb = await tc.get(f"/badge/background/1.jpg?url={wide_banner}")
        self.assertEqual(rp.status_code, 200)
        self.assertEqual(rp.mimetype, "image/jpeg")
        self.assertEqual(rb.status_code, 200)
        self.assertEqual(rb.mimetype, "image/jpeg")

    async def test_poster_key_safety_everywhere(self):
        app = create_app()
        self.assertTrue(is_safe_poster_key("t0-free-rpdb"))
        unsafe_keys = ("a/../b", "k?x=1", "k#f")
        for bad in unsafe_keys:
            self.assertFalse(is_safe_poster_key(bad))
            self.assertIsNone(build_rpdb_poster_url(bad, "series", imdb_id="tt0213338"))
            self.assertIsNone(build_top_poster_url(bad, "series", imdb_id="tt0213338"))
            self.assertEqual(
                build_custom_poster_url(
                    "https://cdn.example/{rpdb_key}/{imdb_id}.jpg",
                    fallback_poster="https://fallback.example/a.jpg",
                    imdb_id="tt0213338",
                    rpdb_key=bad,
                ),
                "https://fallback.example/a.jpg",
            )
            self.assertEqual(
                build_custom_poster_url(
                    "https://cdn.example/{top_key}/{imdb_id}.jpg",
                    fallback_poster="https://fallback.example/a.jpg",
                    imdb_id="tt0213338",
                    top_key=bad,
                ),
                "https://fallback.example/a.jpg",
            )

        mock_client = MagicMock(get=AsyncMock())
        async with app.test_client() as tc:
            with patch("app.services.http.get_client", return_value=mock_client):
                for bad in unsafe_keys:
                    r1 = await tc.post("/rpdb/validation", json={"api_key": bad})
                    self.assertEqual(r1.status_code, 400)
                    self.assertEqual((await r1.get_json())["message"], "Invalid RPDB API key")
                    r2 = await tc.post("/top_poster/validation", json={"api_key": bad})
                    self.assertEqual(r2.status_code, 400)
                    self.assertEqual((await r2.get_json())["message"], "Invalid TOP Posters API key")
        mock_client.get.assert_not_called()

        for field in ("rpdb_api_key", "top_poster_key"):
            for bad in unsafe_keys:
                user = {"uid": "u1", field: "t0-free-rpdb"}
                with patch("app.routes.ui.config_form._save_preferences") as save:
                    res, status = await handle_configure_form(user, {field: bad})
                self.assertEqual(status, 400)
                self.assertEqual(res["status"], "error")
                save.assert_not_called()

        # Valid safe key constructs URL cleanly and saves through form
        self.assertIn(
            "https://api.ratingposterdb.com/t0-free-rpdb/",
            build_rpdb_poster_url("t0-free-rpdb", "series", imdb_id="tt0213338"),
        )
        users = mongomock.MongoClient().test.users
        users.insert_one({"uid": "u1", "manifest_token": "tok", "allow_legacy_uid": False, "is_guest": True})
        with (
            patch("app.routes.ui.config_form.users_collection", users),
            patch("app.routes.ui.config_form.invalidate_user_watchlist_cache"),
            patch("app.services.poster.validate_rpdb_api_key", new=AsyncMock(return_value=True)),
        ):
            res = await handle_configure_form(users.find_one({"uid": "u1"}, {"_id": 0}), {"rpdb_api_key": "t0-free-rpdb"})
        self.assertEqual(res["status"], "success")
        self.assertTrue(res["rpdb_valid"])
        self.assertEqual(users.find_one({"uid": "u1"})["rpdb_api_key"], "t0-free-rpdb")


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


class TestImdbIdForPosters(unittest.IsolatedAsyncioTestCase):

    async def test_meta_passes_imdb_id_to_get_poster_url(self):
        app = Quart(__name__)
        user = {
            "uid": "2000002",
            "poster_provider": "custom",
            "custom_poster_pattern": "https://img/{imdb_id}.jpg",
            "show_page_links": False,
        }
        access = types.SimpleNamespace(user=user, legacy=False, notice_only=False, has_notice=False)
        fake_kitsu = {
            "data": {
                "id": "1",
                "attributes": {
                    "canonicalTitle": "Cowboy Bebop",
                    "titles": {"en": "Cowboy Bebop"},
                    "subtype": "TV",
                    "status": "finished",
                    "posterImage": {"large": "https://kitsu/1.jpg"},
                },
            }
        }
        fake_meta = {"id": "kitsu:1", "type": "series", "name": "Cowboy Bebop", "poster": "https://kitsu/1.jpg", "videos": []}

        with (
            patch.object(meta_routes, "resolve_install", return_value=access),
            patch.object(meta_routes, "resolve", AsyncMock(return_value=("1", "1"))),
            patch.object(meta_routes, "fetch_kitsu_meta", AsyncMock(return_value=fake_kitsu)),
            patch.object(meta_routes, "fetch_anizp_metadata", AsyncMock(return_value={"mappings": {"imdb_id": "tt0213338"}})),
            patch.object(meta_routes, "resolve_external_ids", return_value=("tt0213338", None, None, False)),
            patch.object(meta_routes, "fetch_cinemeta_metadata", AsyncMock(return_value={})),
            patch.object(meta_routes, "fetch_provider_overrides", AsyncMock(return_value=(None, None))),
            patch.object(meta_routes, "get_afl_episode_types", return_value={}),
            patch.object(meta_routes, "get_episode_schedule", return_value=[]),
            patch.object(meta_routes, "get_show_details", AsyncMock(return_value={})),
            patch.object(meta_routes, "get_mal_cast", AsyncMock(return_value=[])),
            patch.object(meta_routes, "get_kitsu_cast", AsyncMock(return_value=[])),
            patch("app.services.tmdb_credits.fetch_person_ids", AsyncMock(return_value=([], True))),
            patch.object(meta_routes, "map_kitsu_to_stremio", return_value=fake_meta),
            patch.object(meta_routes, "apply_provider_overrides", return_value=(None, None)),
            patch("app.services.poster.get_poster_url", return_value="https://img/tt0213338.jpg") as poster_mock,
            patch.object(meta_routes, "build_expired_trackers_notice", return_value=""),
        ):
            async with app.test_request_context("/tok/meta/series/kitsu:1.json"):
                resp = await meta_routes.handle_meta("2000002", "series", "kitsu:1")
                payload = json.loads(await resp.get_data(as_text=True))

        self.assertEqual(payload["meta"]["poster"], "https://img/tt0213338.jpg")
        poster_mock.assert_called_once()
        self.assertEqual(poster_mock.call_args.kwargs.get("imdb_id"), "tt0213338")
