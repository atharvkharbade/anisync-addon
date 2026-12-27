import tests  # noqa: F401  isort: skip

import asyncio
import datetime as dt
import time
import unittest
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import httpx
import mongomock
from quart import Quart
from werkzeug.datastructures import MultiDict

import app.api.anilist as anilist_api
import app.routes.meta as meta_route
import app.routes.meta.fetchers as fetchers
import app.services.recommendations.shared_cache as shared_cache
import app.services.show_details as show_details
from app.api import jikan as jikan_api
from app.routes.meta.stremio import map_kitsu_to_stremio
from app.routes.ui import config_form
from app.services import db as root_db
from app.services import show_page_catalogs


def _kitsu_payload(
    *,
    kitsu_id: str = "42",
    status: str = "finished",
    subtype: str = "tv",
    yt_id: str | None = None,
    ep_count: int = 2,
    episodes: list[dict] | None = None,
) -> dict:
    attrs = {
        "canonicalTitle": "Cowboy Bebop",
        "titles": {"en": "Cowboy Bebop"},
        "synopsis": "Space bounty hunters.",
        "status": status,
        "subtype": subtype,
        "episodeCount": ep_count,
        "startDate": "2025-01-01",
        "posterImage": {"original": "https://img.example/poster.jpg"},
        "coverImage": {"original": "https://img.example/cover.jpg"},
    }
    if yt_id is not None:
        attrs["youtubeVideoId"] = yt_id
    included = episodes if episodes is not None else [
        {
            "id": str(i),
            "type": "episodes",
            "attributes": {"number": i, "canonicalTitle": f"Episode {i}", "airdate": f"2025-01-0{i}"},
        }
        for i in range(1, ep_count + 1)
    ]
    return {"data": {"id": kitsu_id, "type": "anime", "attributes": attrs}, "included": included}


def _anilist_details_response(*, status: str = "FINISHED", trailer_id: str | None = "dQw4w9WgXcQ", count: int = 14) -> dict:
    edges = []
    for i in range(1, count + 1):
        edges.append(
            {
                "role": "SUPPORTING" if i <= 2 else "MAIN",
                "node": {"id": 100 + i, "name": {"full": f"Char {i}"}, "image": {"large": f"https://img/c{i}.jpg"}},
                "voiceActors": [
                    {
                        "id": 200 + i,
                        "name": {"full": f"VA {i}"},
                        "image": {"large": f"https://img/va{i}.jpg"},
                    }
                ],
            }
        )
    # Include one character without a Japanese VA to confirm it is skipped
    edges.insert(
        0,
        {
            "role": "MAIN",
            "node": {"id": 999, "name": {"full": "Silent Char"}, "image": {}},
            "voiceActors": [],
        },
    )
    return {
        "data": {
            "Media": {
                "id": 1,
                "status": status,
                "genres": ["Action", "Sci-Fi"],
                "trailer": {"id": trailer_id, "site": "youtube"} if trailer_id else None,
                "studios": {
                    "nodes": [
                        {"id": 14, "name": "Sunrise", "isAnimationStudio": True},
                        {"id": 99, "name": "Bandai Visual", "isAnimationStudio": False},
                    ]
                },
                "staff": {
                    "edges": [
                        {"role": "Director", "node": {"id": 501, "name": {"full": "Shinichiro Watanabe"}}},
                        {"role": "Original Creator", "node": {"id": 502, "name": {"full": "Hajime Yatate"}}},
                        {"role": "Music", "node": {"id": 503, "name": {"full": "Yoko Kanno"}}},
                    ]
                },
                "characters": {"edges": edges},
            }
        }
    }


class TestShowDetailsAndTrailers(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = mongomock.MongoClient().db
        fetchers._inflight.clear()
        self.enterContext(patch("app.services.db.db", self.db))
        self.enterContext(patch.object(shared_cache, "quota", self.db.anime_rec_quota))

    async def test_anilist_query_has_no_token_and_caches_ttls(self):
        with patch.object(anilist_api, "_gql", AsyncMock(return_value=_anilist_details_response(status="FINISHED"))) as gql:
            details = await show_details.get_show_details("1", None)
        self.assertIsNone(gql.call_args.args[0])
        self.assertEqual(details["genres"], ["Action", "Sci-Fi"])
        self.assertEqual(details["studios"], [{"id": 14, "name": "Sunrise"}])
        self.assertEqual(
            details["staff"],
            [
                {"id": 501, "name": "Shinichiro Watanabe", "role": "Director"},
                {"id": 502, "name": "Hajime Yatate", "role": "Original Creator"},
            ],
        )
        # Main characters come first (index 3..14 in _anilist_details_response) and cap at 12
        self.assertEqual(len(details["characters"]), 12)
        self.assertEqual(details["characters"][0]["va_id"], "al:203")
        self.assertEqual(details["trailer"], "dQw4w9WgXcQ")
        doc = self.db.show_details_cache.find_one({"key": "al:1"})
        delta = doc["expires_at"] - doc["updated_at"]
        self.assertEqual(delta.days, 30)

        with patch.object(anilist_api, "_gql", AsyncMock(return_value=_anilist_details_response(status="RELEASING"))):
            await show_details.get_show_details("2", None)
        doc2 = self.db.show_details_cache.find_one({"key": "al:2"})
        # Airing shows refresh twice a day so new AniList air times land quickly.
        self.assertEqual(doc2["expires_at"] - doc2["updated_at"], dt.timedelta(hours=12))

        with patch.object(anilist_api, "_gql", AsyncMock(return_value={"data": {"Media": None}})):
            empty = await show_details.get_show_details("3", None)
        self.assertEqual(empty["characters"], [])
        doc3 = self.db.show_details_cache.find_one({"key": "al:3"})
        self.assertEqual((doc3["expires_at"] - doc3["updated_at"]).total_seconds(), 6 * 3600)

    async def test_quota_deferred_does_not_cache_and_marks_degraded(self):
        with patch.object(
            anilist_api, "_gql", AsyncMock(side_effect=anilist_api.AnilistRecommendationDeferred("quota"))
        ):
            details = await show_details.get_show_details("77", None)
        self.assertTrue(details.get("degraded"))
        self.assertIsNone(self.db.show_details_cache.find_one({"key": "al:77"}))

    async def test_only_needed_sources_fetched_and_cooldown_still_fetches_public(self):
        app = Quart(__name__)
        app.register_blueprint(meta_route.meta_bp)
        user = {
            "uid": "u_cd",
            "cast_source": "off",
            "anilist_last_auth_error_at": time.time(),
        }
        access = SimpleNamespace(user=user, legacy=False, notice_only=False, has_notice=False)
        kitsu_with_yt = _kitsu_payload(yt_id="abcDEF12345")

        with ExitStack() as stack:
            stack.enter_context(patch.object(meta_route, "resolve_install", return_value=access))
            stack.enter_context(patch.object(meta_route, "is_valid_user_id", return_value=True))
            stack.enter_context(patch.object(meta_route, "resolve_external_ids", return_value=(None, None, None, False)))
            stack.enter_context(patch.object(meta_route, "resolve", AsyncMock(return_value=("55", "55"))))
            stack.enter_context(patch.object(meta_route, "fetch_kitsu_meta", AsyncMock(return_value=kitsu_with_yt)))
            stack.enter_context(patch.object(meta_route, "fetch_anizp_metadata", AsyncMock(return_value={})))
            stack.enter_context(patch.object(meta_route, "fetch_provider_overrides", AsyncMock(return_value=(None, None))))
            gd = stack.enter_context(patch.object(meta_route, "get_show_details", AsyncMock(return_value={})))
            gm = stack.enter_context(patch.object(meta_route, "get_mal_cast", AsyncMock(return_value=[])))
            gk = stack.enter_context(patch.object(meta_route, "get_kitsu_cast", AsyncMock(return_value={"characters": []})))

            resp = await app.test_client().get("/tok/meta/series/kitsu:42.json")
            self.assertEqual(resp.status_code, 200)
            # AniList details back the always-on genre, studio and people links.
            gd.assert_called_once()
            gm.assert_not_called()
            gk.assert_not_called()

        # Invalid Kitsu trailer id triggers AniList fetch even when cast_source is cinemeta
        user["cast_source"] = "cinemeta"
        kitsu_bad_yt = _kitsu_payload(yt_id="bad")
        with ExitStack() as stack:
            stack.enter_context(patch.object(meta_route, "resolve_install", return_value=access))
            stack.enter_context(patch.object(meta_route, "is_valid_user_id", return_value=True))
            stack.enter_context(patch.object(meta_route, "resolve_external_ids", return_value=(None, None, None, False)))
            stack.enter_context(patch.object(meta_route, "resolve", AsyncMock(return_value=("55", "55"))))
            stack.enter_context(patch.object(meta_route, "fetch_kitsu_meta", AsyncMock(return_value=kitsu_bad_yt)))
            stack.enter_context(patch.object(meta_route, "fetch_anizp_metadata", AsyncMock(return_value={})))
            stack.enter_context(patch.object(meta_route, "fetch_provider_overrides", AsyncMock(return_value=(None, None))))
            stack.enter_context(patch.object(anilist_api, "_gql", AsyncMock(return_value=_anilist_details_response(trailer_id="validYT1234"))))
            resp = await app.test_client().get("/tok/meta/series/kitsu:42.json")
            body = await resp.get_json()
        self.assertEqual(body["meta"]["trailers"], [{"source": "validYT1234", "type": "Trailer"}])
        self.assertEqual(body["meta"]["trailerStreams"], [{"title": "Trailer", "ytId": "validYT1234"}])

    async def test_budget_timeout_leaves_fetch_running_and_marks_degraded(self):
        app = Quart(__name__)
        app.register_blueprint(meta_route.meta_bp)
        user = {"uid": "u_timeout", "cast_source": "anilist"}
        access = SimpleNamespace(user=user, legacy=False, notice_only=False, has_notice=False)
        gate = asyncio.Event()

        async def slow_gql(*_args, **_kwargs):
            await gate.wait()
            return _anilist_details_response()

        with ExitStack() as stack:
            stack.enter_context(patch.object(meta_route, "resolve_install", return_value=access))
            stack.enter_context(patch.object(meta_route, "is_valid_user_id", return_value=True))
            stack.enter_context(patch.object(meta_route, "resolve_external_ids", return_value=(None, None, None, False)))
            stack.enter_context(patch.object(meta_route, "resolve", AsyncMock(return_value=("88", "88"))))
            stack.enter_context(patch.object(meta_route, "fetch_kitsu_meta", AsyncMock(return_value=_kitsu_payload())))
            stack.enter_context(patch.object(meta_route, "fetch_anizp_metadata", AsyncMock(return_value={})))
            stack.enter_context(patch.object(meta_route, "fetch_provider_overrides", AsyncMock(return_value=(None, None))))
            stack.enter_context(patch.object(anilist_api, "_gql", side_effect=slow_gql))
            # Keep TMDB person lookups off the network; this test is about the AniList budget.
            stack.enter_context(patch("app.services.tmdb_credits.has_credentials", return_value=False))

            # Wait briefly by forcing _budget to tiny cap
            orig_wait_for = asyncio.wait_for

            async def fast_timeout(coro, timeout=None):
                if timeout is not None and timeout <= 2.5:
                    return await orig_wait_for(coro, timeout=0.02)
                return await orig_wait_for(coro, timeout=timeout)

            with patch.object(meta_route.asyncio, "wait_for", side_effect=fast_timeout):
                resp = await app.test_client().get("/tok/meta/series/kitsu:42.json")
            self.assertIn("max-age=300", resp.headers.get("Cache-Control", ""))

            gate.set()
            await asyncio.sleep(0.05)

            # Next load finds it cached
            resp2 = await app.test_client().get("/tok/meta/series/kitsu:42.json")
            body2 = await resp2.get_json()
            self.assertEqual(len(body2["meta"]["app_extras"]["cast"]), 12)
            self.assertIn("max-age=86400", resp2.headers.get("Cache-Control", ""))

    def test_trailer_order_validation_and_movies(self):
        # Kitsu > AniList > Jikan
        m1 = map_kitsu_to_stremio(
            _kitsu_payload(subtype="movie", yt_id="kitsuYT1234", ep_count=1),
            "kitsu:42",
            show_details={"trailer": "alYT1234567"},
            mal_data={"trailer": {"youtube_id": "malYT123456"}},
        )
        self.assertEqual(m1["type"], "movie")
        self.assertEqual(m1["trailers"], [{"source": "kitsuYT1234", "type": "Trailer"}])
        self.assertEqual(m1["trailerStreams"], [{"title": "Trailer", "ytId": "kitsuYT1234"}])

        # Invalid Kitsu falls through to AniList, invalid AniList falls through to Jikan
        m2 = map_kitsu_to_stremio(
            _kitsu_payload(yt_id="short"),
            "kitsu:42",
            show_details={"trailer": "bad$char123"},
            mal_data={"trailer": {"youtube_id": "malYT123456"}},
        )
        self.assertEqual(m2["trailers"], [{"source": "malYT123456", "type": "Trailer"}])

    async def test_cast_sources_and_fallbacks(self):
        # MAL cast picks Japanese VA and caches under mal:<id>
        jikan_chars = [
            {
                "role": "Supporting",
                "character": {"name": "Ed"},
                "voice_actors": [{"language": "Japanese", "person": {"mal_id": 10, "name": "Tada, Aoi", "images": {"jpg": {"image_url": "https://mal/10.jpg"}}}}],
            },
            {
                "role": "Main",
                "character": {"name": "Spike"},
                "voice_actors": [
                    {"language": "English", "person": {"mal_id": 99, "name": "Blum, Steve", "images": {}}},
                    {"language": "Japanese", "person": {"mal_id": 11, "name": "Yamadera, Kouichi", "images": {"jpg": {"image_url": "https://mal/11.jpg"}}}},
                ],
            },
        ]
        with patch("app.api.jikan.get_anime_characters", AsyncMock(return_value=jikan_chars)):
            mal_cast = await show_details.get_mal_cast("1", is_finished=True)
        self.assertEqual(mal_cast[0]["va_id"], "mal:11")
        self.assertEqual(mal_cast[1]["va_id"], "mal:10")
        self.assertIsNotNone(self.db.show_details_cache.find_one({"key": "mal:v2:1"}))

        # Kitsu cast keeps featured order and has va_id=None
        kitsu_cast_json = {
            "data": [
                {
                    "id": "1",
                    "type": "castings",
                    "relationships": {
                        "character": {"data": {"type": "characters", "id": "c1"}},
                        "person": {"data": {"type": "people", "id": "p1"}},
                    },
                }
            ],
            "included": [
                {"id": "c1", "type": "characters", "attributes": {"name": "Spike", "image": {"original": "https://k/c1.jpg"}}},
                {"id": "p1", "type": "people", "attributes": {"name": "Kouichi Yamadera", "image": {"original": "https://k/p1.jpg"}}},
            ],
        }
        client = AsyncMock()
        client.get.return_value = httpx.Response(200, json=kitsu_cast_json)
        with patch.object(show_details, "get_client", return_value=client):
            kitsu_cast = await show_details.get_kitsu_cast("42", is_finished=False)
        self.assertEqual(kitsu_cast["characters"][0]["va_name"], "Kouichi Yamadera")
        self.assertIsNone(kitsu_cast["characters"][0]["va_id"])
        self.assertIsNotNone(self.db.show_details_cache.find_one({"key": "kitsu:42"}))

        cinemeta = {
            "genres": ["Drama"],
            "links": [{"name": "Steve Blum", "category": "Cast", "url": "stremio:///search?search=Steve%20Blum"}],
        }
        # Empty source falls back to Cinemeta
        meta_fb = map_kitsu_to_stremio(_kitsu_payload(), "kitsu:42", cinemeta_data=cinemeta, cast_source="mal", cast_items=[])
        self.assertEqual(meta_fb["links"], cinemeta["links"])
        self.assertEqual(meta_fb["app_extras"]["cast"], [{"name": "Steve Blum"}])

        # Off gives nothing
        meta_off = map_kitsu_to_stremio(_kitsu_payload(), "kitsu:42", cinemeta_data=cinemeta, cast_source="off")
        self.assertEqual(meta_off["links"], [])
        self.assertNotIn("app_extras", meta_off)

        # Cinemeta keeps exact links and adds names-only app_extras.cast
        meta_cm = map_kitsu_to_stremio(_kitsu_payload(), "kitsu:42", cinemeta_data=cinemeta, cast_source="cinemeta")
        self.assertEqual(meta_cm["links"], cinemeta["links"])
        self.assertEqual(meta_cm["app_extras"]["cast"], [{"name": "Steve Blum"}])

        # Directors and Writers from AniList staff
        al_details = {
            "genres": ["Action"],
            "studios": [],
            "staff": [
                {"id": 1, "name": "Dir Name", "role": "Director"},
                {"id": 2, "name": "Creator Name", "role": "Original Creator"},
            ],
            "characters": [],
        }
        meta_staff = map_kitsu_to_stremio(
            _kitsu_payload(), "kitsu:42", cinemeta_data=cinemeta, cast_source="mal", cast_items=mal_cast, show_details=al_details
        )
        self.assertEqual(meta_staff["app_extras"]["directors"], [{"name": "Dir Name"}])
        self.assertEqual(meta_staff["app_extras"]["writers"], [{"name": "Creator Name"}])
        self.assertTrue(any(link["category"] == "Directors" and link["name"] == "Dir Name" for link in meta_staff["links"]))
        self.assertTrue(any(link["category"] == "Writers" and link["name"] == "Creator Name" for link in meta_staff["links"]))

    async def test_cast_source_settings_save(self):
        self.assertIn("cast_source", config_form._PREFERENCE_FIELDS)
        for val, expected in (
            ("anilist", "anilist"),
            ("mal", "mal"),
            ("kitsu", "kitsu"),
            ("cinemeta", "cinemeta"),
            ("off", "off"),
            ("invalid", "anilist"),
            ("", "anilist"),
        ):
            user = {"uid": "u1", "manifest_token": "tok1", "cast_source": "kitsu"}
            with patch.object(config_form, "_save_preferences", side_effect=lambda _orig, draft, *_a: (draft, 200)) as save_mock:
                await config_form.handle_configure_form(user, MultiDict({"cast_source": val}))
            self.assertEqual(save_mock.call_args.args[1]["cast_source"], expected)

        # Omitting cast_source keeps stored choice
        user_keep = {"uid": "u2", "manifest_token": "tok2", "cast_source": "mal"}
        with patch.object(config_form, "_save_preferences", side_effect=lambda _orig, draft, *_a: (draft, 200)) as save_mock:
            await config_form.handle_configure_form(user_keep, MultiDict({"title_language": "romaji"}))
        self.assertEqual(save_mock.call_args.args[1]["cast_source"], "mal")


class TestTemporaryFailures(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = mongomock.MongoClient()["anisync_a6"]
        self.cache = self.db.get_collection("show_details_cache")

    async def test_anilist_timeout_and_5xx_not_cached_but_null_media_cached(self):
        req = httpx.Request("POST", "https://graphql.anilist.co")
        err_500 = httpx.HTTPStatusError("err", request=req, response=httpx.Response(500, request=req))
        with (
            patch.object(root_db, "db", self.db),
            patch.object(anilist_api, "_gql", AsyncMock(side_effect=[httpx.ReadTimeout("timeout"), err_500, {"data": {"Media": None}}])) as gql,
        ):
            res1 = await show_details.get_show_details(101)
            self.assertTrue(res1.get("degraded"))
            self.assertIsNone(self.cache.find_one({"key": "al:101"}))

            res2 = await show_details.get_show_details(101)
            self.assertTrue(res2.get("degraded"))
            self.assertIsNone(self.cache.find_one({"key": "al:101"}))

            res3 = await show_details.get_show_details(101)
            self.assertNotIn("degraded", res3)
            self.assertIsNotNone(self.cache.find_one({"key": "al:101"}))
            self.assertEqual(gql.await_count, 3)

    async def test_kitsu_cast_5xx_and_timeout_not_cached_but_404_cached(self):
        req = httpx.Request("GET", "https://kitsu.io/api/edge/castings")
        fake_client = Mock()
        fake_client.get = AsyncMock(side_effect=[
            httpx.ReadTimeout("timeout"),
            httpx.Response(503, request=req),
            httpx.Response(404, request=req),
        ])
        with (
            patch.object(root_db, "db", self.db),
            patch.object(show_details, "get_client", return_value=fake_client),
        ):
            r1 = await show_details.get_kitsu_cast("202")
            self.assertTrue(r1.get("degraded"))
            self.assertIsNone(self.cache.find_one({"key": "kitsu:202"}))

            r2 = await show_details.get_kitsu_cast("202")
            self.assertTrue(r2.get("degraded"))
            self.assertIsNone(self.cache.find_one({"key": "kitsu:202"}))

            r3 = await show_details.get_kitsu_cast("202")
            self.assertNotIn("degraded", r3)
            self.assertIsNotNone(self.cache.find_one({"key": "kitsu:202"}))
            self.assertEqual(fake_client.get.await_count, 3)

    async def test_mal_cast_jikan_failure_not_cached_but_404_cached(self):
        req = httpx.Request("GET", "https://api.jikan.moe/v4/anime/303/characters")
        fake_client = Mock()
        fake_client.get = AsyncMock(side_effect=[
            httpx.Response(500, request=req),
            httpx.ReadTimeout("timeout"),
            httpx.Response(404, request=req),
        ])
        with (
            patch.object(root_db, "db", self.db),
            patch.object(jikan_api, "get_jikan_endpoints", return_value=["https://api.jikan.moe/v4"]),
            patch.object(jikan_api, "get_client", return_value=fake_client),
        ):
            r1 = await show_details.get_mal_cast("303")
            self.assertEqual(r1, [])
            self.assertIsNone(self.cache.find_one({"key": "mal:v2:303"}))

            r2 = await show_details.get_mal_cast("303")
            self.assertEqual(r2, [])
            self.assertIsNone(self.cache.find_one({"key": "mal:v2:303"}))

            r3 = await show_details.get_mal_cast("303")
            self.assertEqual(r3, [])
            self.assertIsNotNone(self.cache.find_one({"key": "mal:v2:303"}))

            # Other callers without raise_on_error still receive None on failure.
            fake_client.get = AsyncMock(return_value=httpx.Response(500, request=req))
            self.assertIsNone(await jikan_api.get_anime_characters("304"))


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


class TestJikanPersonErrors(unittest.IsolatedAsyncioTestCase):

    async def test_jikan_person_error_marks_failed_and_404_returns_empty(self):
        with patch.object(jikan_api, "_jikan_request", AsyncMock(side_effect=jikan_api.JikanRequestError("503"))):
            items, rate_limited, failed = await show_page_catalogs._fetch_mal_person_raw(12345)
        self.assertEqual(items, [])
        self.assertFalse(rate_limited)
        self.assertTrue(failed)

        # Genuine 404 returns None -> empty, not failed
        fake_client = MagicMock()
        fake_resp = MagicMock(status_code=404)
        fake_client.get = AsyncMock(return_value=fake_resp)
        with (
            patch.object(jikan_api, "get_jikan_endpoints", return_value=["https://api.jikan.moe/v4"]),
            patch.object(jikan_api, "get_client", return_value=fake_client),
        ):
            person = await jikan_api.get_person_full(99999999, raise_on_error=True)
        self.assertIsNone(person)


class MalCastNames(unittest.TestCase):
    def test_family_comma_given_is_flipped(self):
        from app.services.show_details import _given_first
        self.assertEqual(_given_first("Morita, Masakazu"), "Masakazu Morita")
        self.assertEqual(_given_first("Mamoru Miyano"), "Mamoru Miyano")
        self.assertEqual(_given_first("Kana"), "Kana")
        self.assertEqual(_given_first(None), "")
