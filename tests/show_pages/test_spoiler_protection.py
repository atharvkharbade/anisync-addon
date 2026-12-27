import tests  # noqa: F401  isort: skip

import io
import struct
import unittest
import urllib.parse
import zlib
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import mongomock
from PIL import Image, ImageStat

from app.factory import create_app
from app.routes.meta import handle_meta
from app.services.spoiler_protection import (
    MAX_BLUR_IMAGE_BYTES,
    apply_spoiler_protection,
    blur_thumbnail_url,
    normalize_spoiler_protection,
    sign_blur_url,
)
from config import Config


def _make_striped_jpeg(width: int = 1280, height: int = 720) -> bytes:
    img = Image.new("RGB", (width, height))
    pixels = img.load()
    for y in range(height):
        for x in range(width):
            pixels[x, y] = (255, 255, 255) if ((x // 8) + (y // 8)) % 2 == 0 else (0, 0, 0)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=95)
    return buf.getvalue()


def _make_fake_huge_png_header(width: int = 8000, height: int = 6000) -> bytes:
    """Minimal PNG signature + IHDR claiming > 40MP (48MP) without huge pixel data."""
    ihdr_data = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    ihdr_crc = zlib.crc32(b"IHDR" + ihdr_data) & 0xFFFFFFFF
    ihdr = struct.pack(">I", 13) + b"IHDR" + ihdr_data + struct.pack(">I", ihdr_crc)
    iend_crc = zlib.crc32(b"IEND") & 0xFFFFFFFF
    iend = struct.pack(">I", 0) + b"IEND" + struct.pack(">I", iend_crc)
    return b"\x89PNG\r\n\x1a\n" + ihdr + iend


def _make_kitsu_anime(status: str = "finished", ep_count: int = 6) -> dict:
    return {
        "data": {
            "id": "10",
            "attributes": {
                "canonicalTitle": "Spoiler Test Anime",
                "titles": {"en": "Spoiler Test Anime"},
                "synopsis": "Show synopsis.",
                "status": status,
                "subtype": "TV",
                "episodeCount": ep_count,
                "posterImage": {"large": "https://media.kitsu.app/poster.jpg"},
            },
        }
    }


def _make_anizp(ep_count: int = 6, imdb_id: str | None = None) -> dict:
    episodes = {}
    for idx in range(1, ep_count + 1):
        episodes[str(idx)] = {
            "episodeNumber": idx,
            "title": {"en": f"Episode {idx} Title"},
            "summary": f"Spoiler summary for episode {idx}",
            "overview": f"Spoiler summary for episode {idx}",
            "image": f"https://media.kitsu.app/ep_{idx}.jpg",
            "airDateUtc": "2020-01-01T00:00:00Z",
        }
    return {
        "mappings": {"kitsu_id": 10, "mal_id": 100, "anilist_id": 200, "imdb_id": imdb_id},
        "episodes": episodes,
    }


class _FakeStreamResponse:
    def __init__(self, status_code: int = 200, headers: dict | None = None, chunks: list[bytes] | None = None):
        self.status_code = status_code
        self.headers = headers or {}
        self._chunks = chunks or []

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def aiter_raw(self):
        for chunk in self._chunks:
            yield chunk


class TestSpoilerProtection(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.app = create_app()
        self.app.config["SECRET_KEY"] = "test-secret"
        self._old_secret = Config.SECRET_KEY
        Config.SECRET_KEY = "test-secret"

    def tearDown(self):
        Config.SECRET_KEY = self._old_secret

    def test_normalize_spoiler_protection(self):
        for mode in ("off", "airing", "finished", "all"):
            self.assertEqual(normalize_spoiler_protection(mode), mode)
            self.assertEqual(normalize_spoiler_protection(f" {mode.upper()} "), mode)
        for bad in (None, "", "invalid", "movies", 123):
            self.assertEqual(normalize_spoiler_protection(bad), "off")

    async def test_settings_save_omit_and_ui_copy(self):
        from datetime import UTC, datetime

        user_doc = {
            "uid": "user_7",
            "manifest_token": "tok_spoiler",
            "mal_enabled": False,
            "anilist_enabled": False,
            "simkl_enabled": False,
            "kitsu_enabled": False,
            "last_profile_sync": datetime.now(UTC).replace(tzinfo=None),
        }
        fake_users = mongomock.MongoClient().db["users"]
        fake_users.insert_one(dict(user_doc))

        def _saved_spoiler():
            return (fake_users.find_one({"uid": "user_7"}) or {}).get("spoiler_protection")

        with (
            patch("app.services.db.users.users_collection", fake_users),
            patch("app.routes.auth.access.owns_account", return_value=True),
            patch("app.routes.ui.routes.owns_account", return_value=True),
            patch("app.routes.ui.routes.grants", return_value=Mock(find_one=Mock(return_value=None))),
            patch("app.routes.ui.config_form.users_collection", fake_users),
            patch("app.routes.ui.config_form.invalidate_user_watchlist_cache"),
            patch("app.services.stremio_catalog_push.request_push"),
        ):
            client = self.app.test_client()
            with patch("app.routes.ui.routes.session", {"user": {"uid": "user_7"}}):
                for mode in ("airing", "finished", "all", "off"):
                    resp = await client.post(
                        "/tok_spoiler/configure",
                        form={"user_id": "user_7", "spoiler_protection": mode},
                        headers={"Accept": "application/json"},
                    )
                    self.assertEqual(resp.status_code, 200)
                    self.assertEqual(_saved_spoiler(), mode)

                # Set unknown -> normalizes to off; omitting keeps existing value
                await client.post(
                    "/tok_spoiler/configure",
                    form={"user_id": "user_7", "spoiler_protection": "all"},
                    headers={"Accept": "application/json"},
                )
                self.assertEqual(_saved_spoiler(), "all")
                await client.post("/tok_spoiler/configure", form={"user_id": "user_7"}, headers={"Accept": "application/json"})
                self.assertEqual(_saved_spoiler(), "all")

                await client.post(
                    "/tok_spoiler/configure",
                    form={"user_id": "user_7", "spoiler_protection": "weird"},
                    headers={"Accept": "application/json"},
                )
                self.assertEqual(_saved_spoiler(), "off")

                page = await client.get("/tok_spoiler/configure")
                html = await page.get_data(as_text=True)
            self.assertIn("Spoiler protection", html)
            self.assertIn(
                "Blurs thumbnails and hides descriptions of episodes you haven&#39;t watched yet, based on your tracker progress.",
                html,
            )
            for label in ("Off", "Airing shows", "Finished shows", "All shows"):
                self.assertIn(f">{label}</option>", html)

    async def test_blur_route_security_redirects_limits_and_blur(self):
        source_jpg = _make_striped_jpeg(1280, 720)
        good_url = "https://media.kitsu.app/ep_6.jpg"
        sig = sign_blur_url(good_url)

        client_mock = MagicMock()
        requested_urls = []

        def _fake_stream(method, url, **kwargs):
            requested_urls.append((method, url, kwargs))
            return _FakeStreamResponse(200, chunks=[source_jpg[:2048], source_jpg[2048:]])

        client_mock.stream.side_effect = _fake_stream

        with patch("app.routes.poster.get_client", return_value=client_mock):
            tc = self.app.test_client()

            # Valid signed URL round-trips, shrinks <=640 wide, blurs (variance drops), caches 30d
            resp = await tc.get(f"/blur/thumb.jpg?url={urllib.parse.quote(good_url, safe='')}&sig={sig}")
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.headers["Content-Type"], "image/jpeg")
            self.assertEqual(resp.headers["Cache-Control"], "public, max-age=2592000")
            self.assertEqual(requested_urls[0][2].get("follow_redirects"), False)
            out_bytes = await resp.get_data()
            in_img = Image.open(io.BytesIO(source_jpg)).convert("L")
            out_img = Image.open(io.BytesIO(out_bytes)).convert("L")
            self.assertLessEqual(out_img.size[0], 640)
            in_var = ImageStat.Stat(in_img).var[0]
            out_var = ImageStat.Stat(out_img).var[0]
            self.assertLess(out_var, in_var * 0.5)

            # Missing, wrong, and non-ASCII signatures return 403 without upstream fetches
            client_mock.stream.reset_mock()
            for bad_url in (
                f"/blur/thumb.jpg?url={urllib.parse.quote(good_url, safe='')}",
                f"/blur/thumb.jpg?url={urllib.parse.quote(good_url, safe='')}&sig={'0' * 32}",
                f"/blur/thumb.jpg?url={urllib.parse.quote(good_url, safe='')}&sig={urllib.parse.quote('é' * 32)}",
                f"/blur/thumb.jpg?url={urllib.parse.quote(good_url, safe='')}&sig=short",
            ):
                r = await tc.get(bad_url)
                self.assertEqual(r.status_code, 403)
            client_mock.stream.assert_not_called()

            # Signed untrusted URL returns 404 without fetching
            evil_url = "https://169.254.169.254/latest/meta-data/"
            evil_sig = sign_blur_url(evil_url)
            r = await tc.get(f"/blur/thumb.jpg?url={urllib.parse.quote(evil_url, safe='')}&sig={evil_sig}")
            self.assertEqual(r.status_code, 404)
            client_mock.stream.assert_not_called()

            # Untrusted redirect hop gets 404 and untrusted host is NEVER requested
            hop_calls = []

            def _redirect_stream(_method, url, **_kwargs):
                hop_calls.append(url)
                if url == good_url:
                    return _FakeStreamResponse(302, headers={"Location": "http://127.0.0.1/secret.jpg"})
                raise AssertionError(f"Should never contact {url}")

            client_mock.stream.side_effect = _redirect_stream
            r = await tc.get(f"/blur/thumb.jpg?url={urllib.parse.quote(good_url, safe='')}&sig={sig}")
            self.assertEqual(r.status_code, 404)
            self.assertEqual(hop_calls, [good_url])

            # Body streaming past 10MB stops reading early and returns 404
            chunks_yielded = 0

            class _HugeStream(_FakeStreamResponse):
                async def aiter_raw(self):
                    nonlocal chunks_yielded
                    for _ in range(20):
                        chunks_yielded += 1
                        yield b"x" * (1024 * 1024)

            client_mock.stream.side_effect = lambda *_a, **_kw: _HugeStream(200)
            r = await tc.get(f"/blur/thumb.jpg?url={urllib.parse.quote(good_url, safe='')}&sig={sig}")
            self.assertEqual(r.status_code, 404)
            self.assertEqual(chunks_yielded, (MAX_BLUR_IMAGE_BYTES // (1024 * 1024)) + 1)

            # Huge pixel dimensions (> 40MP) in header rejected before full decode
            huge_png = _make_fake_huge_png_header(8000, 6000)
            client_mock.stream.side_effect = lambda *_a, **_kw: _FakeStreamResponse(200, chunks=[huge_png])
            r = await tc.get(f"/blur/thumb.jpg?url={urllib.parse.quote(good_url, safe='')}&sig={sig}")
            self.assertEqual(r.status_code, 404)

            # Upstream HTTP error gets 404, never a redirect
            client_mock.stream.side_effect = lambda *_a, **_kw: _FakeStreamResponse(502)
            r = await tc.get(f"/blur/thumb.jpg?url={urllib.parse.quote(good_url, safe='')}&sig={sig}")
            self.assertEqual(r.status_code, 404)

    def test_apply_spoiler_protection_drops_untrusted_thumbnail_and_blurs_trusted(self):
        meta = {
            "type": "series",
            "videos": [
                {"episode": 1, "title": "Ep 1", "overview": "Watched", "thumbnail": "https://media.kitsu.app/1.jpg"},
                {"episode": 2, "title": "Ep 2", "overview": "Secret 2", "thumbnail": "https://media.kitsu.app/2.jpg"},
                {"episode": 3, "title": "Ep 3", "overview": "Secret 3", "thumbnail": "https://untrusted.example/3.jpg"},
            ],
        }
        apply_spoiler_protection(meta, 1)
        self.assertEqual(meta["videos"][0]["overview"], "Watched")
        self.assertEqual(meta["videos"][0]["thumbnail"], "https://media.kitsu.app/1.jpg")
        self.assertEqual(meta["videos"][1]["overview"], "")
        self.assertEqual(meta["videos"][1]["title"], "Ep 2")
        self.assertEqual(meta["videos"][1]["thumbnail"], blur_thumbnail_url("https://media.kitsu.app/2.jpg"))
        self.assertEqual(meta["videos"][2]["overview"], "")
        self.assertIsNone(meta["videos"][2]["thumbnail"])

    async def _run_handle_meta(
        self,
        *,
        user: dict,
        media_type: str = "series",
        kitsu_status: str = "finished",
        al_override: dict | None = None,
        local_status: dict | None = None,
        live_kitsu_status: dict | None = None,
        anizp_ep_types: dict | None = None,
        ep_count: int = 6,
    ):
        kitsu_data = _make_kitsu_anime(status=kitsu_status, ep_count=ep_count)
        anizp_data = _make_anizp(ep_count=ep_count)
        if media_type == "movie":
            kitsu_data["data"]["attributes"]["subtype"] = "movie"
            kitsu_data["data"]["attributes"]["episodeCount"] = 1
            anizp_data = _make_anizp(ep_count=1)
        if anizp_ep_types:
            for ep_num, ep_type in anizp_ep_types.items():
                anizp_data["episodes"][str(ep_num)]["episodeType"] = ep_type

        lookup_mock = AsyncMock(return_value=live_kitsu_status)

        access = SimpleNamespace(user=user, legacy=False, notice_only=False, has_notice=False)
        with ExitStack() as stack:
            stack.enter_context(patch("app.routes.meta.resolve_install", return_value=access))
            stack.enter_context(patch("app.routes.meta.resolve", AsyncMock(return_value=("100", "200"))))
            stack.enter_context(
                patch("app.routes.meta.resolve_external_ids", Mock(return_value=(None, None, None, False)))
            )
            stack.enter_context(patch("app.routes.meta.fetch_kitsu_meta", AsyncMock(return_value=kitsu_data)))
            stack.enter_context(patch("app.routes.meta.fetch_anizp_metadata", AsyncMock(return_value=anizp_data)))
            stack.enter_context(patch("app.routes.meta.fetch_cinemeta_metadata", AsyncMock(return_value={})))
            stack.enter_context(patch("app.routes.meta.fetch_provider_overrides", AsyncMock(return_value=(None, al_override))))
            stack.enter_context(patch("app.routes.meta.lookup_kitsu_status", lookup_mock))
            stack.enter_context(patch("app.services.db.get_user_anime_meta_status", return_value=local_status))
            stack.enter_context(
                patch(
                    "app.services.db.get_user_watch_progress",
                    return_value=(local_status or {}).get("progress", 0),
                )
            )
            stack.enter_context(patch("app.routes.meta.get_afl_episode_types", return_value=anizp_ep_types or {}))
            stack.enter_context(patch("app.routes.meta.get_episode_schedule", return_value=[]))
            stack.enter_context(patch("app.routes.meta.get_show_details", AsyncMock(return_value={})))
            stack.enter_context(patch("app.routes.meta.get_mal_cast", AsyncMock(return_value=[])))
            stack.enter_context(patch("app.routes.meta.get_kitsu_cast", AsyncMock(return_value=[])))
            async with self.app.test_request_context("/user_7/meta/series/kitsu%3A10.json"):
                resp = await handle_meta("user_7", media_type, "kitsu:10")
        return resp, (await resp.get_json())["meta"], lookup_mock

    async def test_scope_progress_hidden_movies_and_cache_tiers(self):
        base_user = {
            "uid": "user_7",
            "show_page_links": False,
            "show_watched_tags": False,
            "show_filler_tags": False,
        }

        # 1. airing mode + unknown Kitsu status + AniList RELEASING override -> protected + 60s cache
        resp, meta, _ = await self._run_handle_meta(
            user={**base_user, "spoiler_protection": "airing", "metadata_provider": "anilist"},
            kitsu_status="",
            al_override={"status": "RELEASING"},
            ep_count=3,
        )
        self.assertEqual(meta["videos"][0]["overview"], "")
        self.assertIn("/blur/thumb.jpg?", meta["videos"][0]["thumbnail"])
        self.assertEqual(resp.headers["Cache-Control"], "public, max-age=60, stale-while-revalidate=120")

        # 2. unknown Kitsu status + AniList NOT fetched + no future time -> counts as finished
        resp_airing_fin, meta_airing_fin, _ = await self._run_handle_meta(
            user={**base_user, "spoiler_protection": "airing"},
            kitsu_status="",
            al_override=None,
            ep_count=3,
        )
        self.assertEqual(meta_airing_fin["videos"][0]["overview"], "Spoiler summary for episode 1")
        self.assertNotIn("max-age=60", resp_airing_fin.headers["Cache-Control"])

        resp_fin, meta_fin, _ = await self._run_handle_meta(
            user={**base_user, "spoiler_protection": "finished"},
            kitsu_status="",
            al_override=None,
            ep_count=3,
        )
        self.assertEqual(meta_fin["videos"][0]["overview"], "")
        self.assertEqual(resp_fin.headers["Cache-Control"], "public, max-age=60, stale-while-revalidate=120")

        # 3. all mode applies to both finished and airing
        for status in ("finished", "current"):
            resp_all, meta_all, _ = await self._run_handle_meta(
                user={**base_user, "spoiler_protection": "all"},
                kitsu_status=status,
                ep_count=2,
            )
            self.assertEqual(meta_all["videos"][0]["overview"], "")
            self.assertEqual(resp_all.headers["Cache-Control"], "public, max-age=60, stale-while-revalidate=120")

        # 4. movie is never touched
        resp_mov, meta_mov, _ = await self._run_handle_meta(
            user={**base_user, "spoiler_protection": "all"},
            media_type="movie",
            kitsu_status="finished",
            ep_count=1,
        )
        self.assertEqual(meta_mov["videos"][0]["overview"], "Show synopsis.")
        self.assertNotIn("/blur/thumb.jpg", meta_mov["videos"][0].get("thumbnail") or "")
        self.assertNotIn("max-age=60", resp_mov.headers["Cache-Control"])

        # 5. Kitsu-only account, empty local status cache, live Kitsu progress 5, tags off
        _, meta_kitsu, lookup_mock = await self._run_handle_meta(
            user={**base_user, "spoiler_protection": "finished", "kitsu_link_id": "klink"},
            kitsu_status="finished",
            local_status=None,
            live_kitsu_status={"progress": 5, "status": "current"},
            ep_count=7,
        )
        lookup_mock.assert_awaited_once()
        self.assertEqual(meta_kitsu["videos"][4]["overview"], "Spoiler summary for episode 5")
        self.assertEqual(meta_kitsu["videos"][4]["thumbnail"], "https://media.kitsu.app/ep_5.jpg")
        self.assertEqual(meta_kitsu["videos"][5]["overview"], "")
        self.assertIn("/blur/thumb.jpg?", meta_kitsu["videos"][5]["thumbnail"])
        self.assertEqual(meta_kitsu["videos"][6]["overview"], "")

        # 6. Hidden episode removed before spoiler protection still leaves other episodes intact
        _, meta_skip, _ = await self._run_handle_meta(
            user={**base_user, "spoiler_protection": "all", "skip_filler_episodes": True},
            kitsu_status="finished",
            local_status={"progress": 1},
            anizp_ep_types={2: "filler"},
            ep_count=4,
        )
        self.assertEqual([v["episode"] for v in meta_skip["videos"]], [1, 3, 4])
        self.assertEqual(meta_skip["videos"][0]["overview"], "Spoiler summary for episode 1")
        self.assertEqual(meta_skip["videos"][1]["overview"], "")
        self.assertEqual(meta_skip["videos"][2]["overview"], "")


class _Stream:
    def __init__(self, status_code=200, headers=None, chunks=None):
        self.status_code = status_code
        self.headers = headers or {}
        self._chunks = chunks or []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def aiter_raw(self):
        for chunk in self._chunks:
            yield chunk


class BlurEncodingTest(unittest.IsolatedAsyncioTestCase):
    async def test_encoded_upstream_is_rejected_and_identity_requested(self):
        app = create_app()
        url = "https://media.kitsu.app/ep_1.jpg"
        calls = []

        def _stream(method, target, **kwargs):
            calls.append(kwargs)
            return _Stream(200, headers={"content-encoding": "gzip"}, chunks=[b"x" * 100])

        client = MagicMock()
        client.stream.side_effect = _stream
        with patch("app.routes.poster.get_client", return_value=client):
            resp = await app.test_client().get(
                f"/blur/thumb.jpg?url={urllib.parse.quote(url, safe='')}&sig={sign_blur_url(url)}"
            )
        self.assertEqual(resp.status_code, 404)
        self.assertEqual(calls[0]["headers"]["Accept-Encoding"], "identity")
