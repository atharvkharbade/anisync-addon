import tests  # noqa: F401  isort: skip

import io
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import mongomock
from PIL import Image

from app.factory import create_app
from app.lib.art_patterns import is_safe_poster_key
from app.routes.meta import handle_meta
from app.routes.poster import MAX_POSTER_IMAGE_BYTES
from app.routes.ui.config_form import handle_configure_form
from app.services.nuvio_watched_push import _read_watched, push as nuvio_push
from app.services.poster.custom import build_custom_poster_url
from app.services.poster.rpdb import build_rpdb_poster_url
from app.services.poster.top_posters import build_top_poster_url
from app.services.recommendations.pipeline.top_picks import diverse_top_picks
from app.services.watched_titles import PushResult, WatchedTitle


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


class TestStressFixesRound2(unittest.IsolatedAsyncioTestCase):
    async def test_fix1_poster_and_background_redirect_ssrf_cap_and_valid(self):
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

    async def test_fix2_key_validation_endpoints_return_400_on_bad_json(self):
        app = create_app()
        endpoints = (
            "/gemini/validation",
            "/deepseek/validation",
            "/rpdb/validation",
            "/top_poster/validation",
            "/fanart/validation",
        )
        bad_bodies = (
            {"api_key": None},
            {"api_key": 123},
            {"api_key": ["x"]},
            ["non-object"],
        )
        async with app.test_client() as tc:
            for ep in endpoints:
                for body in bad_bodies:
                    with self.subTest(endpoint=ep, body=body):
                        resp = await tc.post(ep, json=body)
                        self.assertEqual(resp.status_code, 400)
                        payload = await resp.get_json()
                        self.assertEqual(payload, {"status": "error", "message": "Key cannot be empty"})

    async def test_fix3_poster_key_safety_everywhere(self):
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

    def test_fix5_diverse_top_picks_never_empties_single_genre_rows(self):
        def item(i, genre):
            return {"id": f"al:{i}", "genres": [genre], "studios": [i]}

        three_same = [item(i, "Action") for i in range(3)]
        self.assertEqual(len(diverse_top_picks(three_same, [])), 3)

        five_same = [item(i, "Action") for i in range(5)]
        self.assertEqual(len(diverse_top_picks(five_same, [])), 5)

        mixed = [item(i, "Action") for i in range(7)] + [item(10 + i, "Comedy") for i in range(3)]
        res_mixed = diverse_top_picks(mixed, [])
        self.assertEqual(len(res_mixed), 6)
        self.assertEqual(sum(1 for r in res_mixed if r["genres"][0] == "Action"), 3)
        self.assertEqual(sum(1 for r in res_mixed if r["genres"][0] == "Comedy"), 3)

        self.assertEqual(diverse_top_picks([], []), [])

    async def test_fix6_zero_and_non_ascii_ids_short_circuit_without_resolvers(self):
        app = create_app()
        access = SimpleNamespace(
            legacy=False,
            notice_only=False,
            has_notice=False,
            user={"uid": "u1", "manifest_token": "tok", "hide_nsfw": True},
        )
        with (
            patch("app.routes.meta.resolve_install", return_value=access),
            patch("app.routes.meta.resolve_mal_to_kitsu", new=AsyncMock()) as r_mal,
            patch("app.routes.meta.resolve_anilist_to_kitsu", new=AsyncMock()) as r_al,
            patch("app.routes.meta.resolve_simkl_to_kitsu", new=AsyncMock()) as r_simkl,
            patch("app.routes.meta.resolve", new=AsyncMock(return_value=(None, None))) as r_kitsu,
        ):
            for bad_id in ("anilist:0", "mal:00", "kitsu:0", "mal:\u00b2"):
                async with app.test_request_context(f"/tok/meta/series/{bad_id}.json"):
                    resp = await handle_meta("tok", "series", bad_id)
                    self.assertEqual(await resp.get_json(), {"meta": {}})
            r_mal.assert_not_called()
            r_al.assert_not_called()
            r_simkl.assert_not_called()
            r_kitsu.assert_not_called()

            # Valid kitsu:1 still reaches resolve()
            with (
                patch("app.routes.meta.fetch_anizp_metadata", new=AsyncMock(return_value={})),
                patch("app.routes.meta.fetch_kitsu_meta", new=AsyncMock(return_value=None)),
            ):
                async with app.test_request_context("/tok/meta/series/kitsu:1.json"):
                    await handle_meta("tok", "series", "kitsu:1")
            r_kitsu.assert_called_once_with("1")

    async def test_fix7_nuvio_season_zero_does_not_mark_show_unsafe(self):
        grant = {"account_id": "acc1", "profile_id": "p1"}
        rows = [
            {"id": "r0", "content_id": "kitsu:1", "content_type": "series", "season": 0, "episode": 1},
            {"id": "r1", "content_id": "kitsu:1", "content_type": "series", "season": 1, "episode": 1},
            {"id": "r2", "content_id": "kitsu:1", "content_type": "series", "season": 1, "episode": 2},
            {"id": "r3", "content_id": "kitsu:1", "content_type": "series", "season": 1, "episode": 3},
        ]
        profile = SimpleNamespace(index=0, id="p1")
        with (
            patch("app.services.nuvio_watched_push.nuvio.profiles", new=AsyncMock(return_value=[profile])),
            patch("app.services.nuvio_watched_push.nuvio_user_auth.linked_profile", return_value=profile),
            patch("app.services.nuvio_watched_push.nuvio.watched_cursor", new=AsyncMock(return_value="c1")),
            patch("app.services.nuvio_watched_push.nuvio.watched_page", new=AsyncMock(return_value=rows)),
        ):
            _, watched, unsafe, _ = await _read_watched(lambda op: op("tok"), grant, {"kitsu:1": "series"})
        self.assertEqual(unsafe, set())
        self.assertEqual(watched, {("kitsu:1", 1), ("kitsu:1", 2), ("kitsu:1", 3)})

        pushed = []
        sent_changes = []
        title = WatchedTitle(kitsu_id="1", kind="series", progress=5, total=5, title="Test Show")
        result = PushResult()

        async def _fake_with_access(_grant, fn):
            return await fn("tok")

        async def _fake_push_watched(_token, _idx, changes):
            sent_changes.extend(changes)

        with (
            patch("app.services.nuvio_watched_push.nuvio_user_auth.with_access", side_effect=_fake_with_access),
            patch("app.services.nuvio_watched_push.nuvio.profiles", new=AsyncMock(return_value=[profile])),
            patch("app.services.nuvio_watched_push.nuvio_user_auth.linked_profile", return_value=profile),
            patch("app.services.nuvio_watched_push.nuvio.watched_cursor", new=AsyncMock(return_value="c1")),
            patch("app.services.nuvio_watched_push.nuvio.watched_page", new=AsyncMock(return_value=rows)),
            patch("app.services.nuvio_watched_push.nuvio.push_watched", side_effect=_fake_push_watched),
        ):
            await nuvio_push(
                grant,
                [(title, 0)],
                before_write=lambda: None,
                checkpoint=lambda d: pushed.append(d),
                result=result,
            )
        self.assertEqual(result.titles_updated, 1)
        self.assertEqual([c["episode"] for c in sent_changes], [4, 5])
        self.assertEqual(pushed[-1].get("1"), 5)

        # Truly malformed row (season="x") still marks the show unsafe
        bad_rows = [
            {"id": "rb", "content_id": "kitsu:1", "content_type": "series", "season": "x", "episode": 1},
            {"id": "r1", "content_id": "kitsu:1", "content_type": "series", "season": 1, "episode": 1},
        ]
        with (
            patch("app.services.nuvio_watched_push.nuvio.profiles", new=AsyncMock(return_value=[profile])),
            patch("app.services.nuvio_watched_push.nuvio_user_auth.linked_profile", return_value=profile),
            patch("app.services.nuvio_watched_push.nuvio.watched_cursor", new=AsyncMock(return_value="c1")),
            patch("app.services.nuvio_watched_push.nuvio.watched_page", new=AsyncMock(return_value=bad_rows)),
        ):
            _, watched_bad, unsafe_bad, _ = await _read_watched(lambda op: op("tok"), grant, {"kitsu:1": "series"})
        self.assertEqual(unsafe_bad, {"kitsu:1"})
        self.assertEqual(watched_bad, set())


if __name__ == "__main__":
    unittest.main()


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
