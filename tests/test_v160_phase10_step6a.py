import tests  # noqa: F401  isort: skip

import asyncio
import datetime as dt
import time
import unittest
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import httpx
import mongomock
from quart import Quart
from werkzeug.datastructures import MultiDict

import app.api.anilist as anilist_api
import app.routes.meta as meta_route
import app.routes.meta.fetchers as fetchers
import app.services.recommendations.shared_cache as shared_cache
import app.services.show_details as show_details
from app.routes.meta.stremio import map_kitsu_to_stremio
from app.routes.ui import config_form
from app.services.episode_skip import SkipOptions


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


class TestReleaseTimesAndFreshness(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = mongomock.MongoClient().db
        fetchers._inflight.clear()
        self.enterContext(patch("app.services.db.db", self.db))

    def test_release_times_collection_from_mapper(self):
        now = dt.datetime.now(dt.UTC)
        kitsu = _kitsu_payload(
            ep_count=4,
            episodes=[
                {"id": "1", "type": "episodes", "attributes": {"number": 1, "airdate": "2026-01-01"}},
                {"id": "2", "type": "episodes", "attributes": {"number": 2, "airdate": "2026-01-08"}},
                {"id": "3", "type": "episodes", "attributes": {"number": 3, "airdate": "2026-01-15"}},
                {"id": "4", "type": "episodes", "attributes": {"number": 4, "airdate": "2026-01-22"}},
            ],
        )
        anizp = {
            "episodes": {
                "1": {"airdate": "2026-01-01", "airDateUtc": "2026-01-01T00:00:00Z"},  # exact midnight -> kept
                "2": {"airdate": "2026-01-08"},  # date-only -> ignored
                "3": {"airdate": "2026-01-15", "airDateUtc": "2026-01-20T12:00:00Z"},  # > 1 day from baseline -> ignored
                "4": {"airdate": "2026-01-22", "airDateUtc": "2026-01-22T15:00:00Z"},  # delayed via schedule -> ignored
            }
        }
        schedule_rows = [
            {
                "route": "r1",
                "air_type": "raw",
                "episode": 4,
                "kind": "delayed",
                "at": now,
                "premiere": dt.datetime(2026, 1, 1, 0, 0, tzinfo=dt.UTC),
            },
            # Unanchored/evidence_only row rejected by step 5
            {
                "route": "r1",
                "air_type": "raw",
                "episode": 2,
                "kind": "time",
                "evidence_only": True,
                "at": dt.datetime(2026, 1, 8, 12, 0, tzinfo=dt.UTC),
            },
        ]
        # Give episode 1 as filler and hide filler episodes; ep 1 exact midnight should still be collected!
        # Also anchor episode 4 so delay is accepted: ep 3 raw time in schedule
        schedule_rows.append(
            {
                "route": "r1",
                "air_type": "raw",
                "episode": 3,
                "kind": "time",
                "at": dt.datetime(2026, 1, 15, 10, 0, tzinfo=dt.UTC),
            }
        )
        collected = []
        meta_obj = map_kitsu_to_stremio(
            kitsu,
            "kitsu:42",
            anizp_data=anizp,
            mal_id="42",
            afl_types={1: "filler", 2: "canon", 3: "canon", 4: "canon"},
            skip_options=SkipOptions(filler=True),
            episode_schedule=schedule_rows,
            release_times=collected,
        )
        self.assertNotIn(1, [v["episode"] for v in meta_obj["videos"]])
        self.assertEqual(
            collected,
            [
                dt.datetime(2026, 1, 1, 0, 0, tzinfo=dt.UTC),
                dt.datetime(2026, 1, 15, 10, 0, tzinfo=dt.UTC),
            ],
        )

    async def test_page_cache_tiers_and_clock_driven_kitsu_refresh(self):
        app = Quart(__name__)
        app.register_blueprint(meta_route.meta_bp)
        now = dt.datetime(2026, 11, 30, 12, 0, 0, tzinfo=dt.UTC)
        user = {"uid": "u_cache", "cast_source": "off"}
        access = SimpleNamespace(user=user, legacy=False, notice_only=False, has_notice=False)

        async def call_route(*, status="current", release_times=None, subtype="tv", kitsu_stale=False, al_data=None, personalized=False):
            user["skip_recap_episodes"] = personalized
            kitsu = _kitsu_payload(status=status, subtype=subtype, yt_id="abcDEF12345")

            def fake_map(*args, release_times=None, **kwargs):
                if release_times is not None and _rts:
                    release_times.extend(_rts)
                return {
                    "id": "kitsu:42",
                    "name": "Test",
                    "type": "movie" if subtype == "movie" else "series",
                    "videos": [{"id": "kitsu:42:1", "title": "Ep 1", "episode": 1, "season": 1}],
                }

            _rts = list(release_times or [])

            async def fake_kitsu(*_a, **_kw):
                if kitsu_stale:
                    fetchers._mark_stale("kitsu")
                return kitsu

            with ExitStack() as stack:
                stack.enter_context(patch.object(meta_route, "resolve_install", return_value=access))
                stack.enter_context(patch.object(meta_route, "is_valid_user_id", return_value=True))
                stack.enter_context(patch.object(meta_route, "resolve_external_ids", return_value=(None, None, None, subtype == "movie")))
                stack.enter_context(patch.object(meta_route, "resolve", AsyncMock(return_value=("42", "42"))))
                stack.enter_context(patch.object(meta_route, "fetch_kitsu_meta", side_effect=fake_kitsu))
                stack.enter_context(patch.object(meta_route, "fetch_anizp_metadata", AsyncMock(return_value={})))
                stack.enter_context(patch.object(meta_route, "fetch_provider_overrides", AsyncMock(return_value=(None, al_data))))
                stack.enter_context(patch.object(meta_route, "map_kitsu_to_stremio", side_effect=fake_map))
                stack.enter_context(patch.object(meta_route, "get_show_details", AsyncMock(return_value={})))
                fake_dt = Mock(wraps=dt.datetime)
                fake_dt.now.return_value = now
                stack.enter_context(patch.object(meta_route, "datetime", fake_dt))
                resp = await app.test_client().get("/tok/meta/series/kitsu:42.json")
                return resp.headers.get("Cache-Control", "")

        # 1. Next airing in 20 min -> 1320
        cc = await call_route(release_times=[now + dt.timedelta(minutes=20)])
        self.assertIn("max-age=1320, stale-while-revalidate=600", cc)

        # 2. 30 min after exact airtime -> 300
        cc = await call_route(release_times=[now - dt.timedelta(minutes=30)])
        self.assertIn("max-age=300, stale-while-revalidate=600", cc)

        # 3. Airing series with next airtime 3 days away -> 1800
        cc = await call_route(release_times=[now + dt.timedelta(days=3)])
        self.assertIn("max-age=1800, stale-while-revalidate=600", cc)

        # 4. Finished show with far-off time -> unchanged
        cc = await call_route(status="finished", release_times=[now + dt.timedelta(days=3)])
        self.assertIn("max-age=86400, stale-while-revalidate=604800", cc)

        # 5. Airing show with no known time -> 1800
        cc = await call_route(status="current", release_times=[])
        self.assertIn("max-age=1800, stale-while-revalidate=600", cc)

        # 6. Personalized stays 60
        cc = await call_route(status="current", release_times=[now - dt.timedelta(minutes=10)], personalized=True)
        self.assertIn("max-age=60, stale-while-revalidate=120", cc)

        # 7. Movie and finished show with expired Kitsu -> unchanged
        cc = await call_route(status="finished", subtype="movie", kitsu_stale=True)
        self.assertIn("max-age=86400, stale-while-revalidate=604800", cc)
        cc = await call_route(status="finished", subtype="tv", kitsu_stale=True)
        self.assertIn("max-age=86400, stale-while-revalidate=604800", cc)

        # 8. Finished series with exact time 3 days away and expired Kitsu -> unchanged
        cc = await call_route(status="finished", release_times=[now + dt.timedelta(days=3)], kitsu_stale=True)
        self.assertIn("max-age=86400, stale-while-revalidate=604800", cc)

    async def test_kitsu_ttl_and_clock_driven_refresh(self):
        clock = [dt.datetime(2026, 11, 30, 12, 0, 0)]
        self.enterContext(patch.object(fetchers, "_now_naive_utc", side_effect=lambda: clock[0]))

        # Check TTLs per status
        for kid, status, expected_td in (
            ("101", "current", dt.timedelta(minutes=30)),
            ("102", "unreleased", dt.timedelta(hours=2)),
            ("103", "finished", dt.timedelta(days=7)),
        ):
            client = AsyncMock()
            client.get.return_value = httpx.Response(200, json=_kitsu_payload(kitsu_id=kid, status=status))
            with patch.object(fetchers, "get_client", return_value=client):
                await fetchers.fetch_kitsu_meta(kid)
            doc = self.db.kitsu_meta_cache.find_one({"kitsu_id": kid})
            self.assertEqual(doc["expires_at"] - doc["updated_at"], expected_td)

        # Legacy 2-hour expires_at with 45-minute-old updated_at enters serve-stale-then-refresh
        self.db.kitsu_meta_cache.update_one(
            {"kitsu_id": "200"},
            {
                "$set": {
                    "kitsu_id": "200",
                    "status": "current",
                    "data": _kitsu_payload(kitsu_id="200", status="current", ep_count=1),
                    "updated_at": clock[0] - dt.timedelta(minutes=45),
                    "expires_at": clock[0] + dt.timedelta(minutes=75),
                    "purge_at": clock[0] + dt.timedelta(days=30),
                }
            },
            upsert=True,
        )
        refreshed = _kitsu_payload(kitsu_id="200", status="current", ep_count=2)
        client = AsyncMock()
        client.get.return_value = httpx.Response(200, json=refreshed)
        app = Quart(__name__)
        app.register_blueprint(meta_route.meta_bp)
        access = SimpleNamespace(user={"uid": "u_clk", "cast_source": "off"}, legacy=False, notice_only=False, has_notice=False)
        with ExitStack() as stack:
            stack.enter_context(patch.object(fetchers, "get_client", return_value=client))
            stack.enter_context(patch.object(meta_route, "resolve_install", return_value=access))
            stack.enter_context(patch.object(meta_route, "is_valid_user_id", return_value=True))
            stack.enter_context(patch.object(meta_route, "resolve_external_ids", return_value=(None, None, None, False)))
            stack.enter_context(patch.object(meta_route, "resolve", AsyncMock(return_value=(None, None))))
            stack.enter_context(patch.object(meta_route, "fetch_provider_overrides", AsyncMock(return_value=(None, None))))

            # Request gets expired copy (1 episode) -> 300s cache, background refresh runs
            r1 = await app.test_client().get("/tok/meta/series/kitsu:200.json")
            self.assertIn("max-age=300", r1.headers.get("Cache-Control", ""))
            self.assertEqual(len((await r1.get_json())["meta"]["videos"]), 1)
            await asyncio.sleep(0.05)

            # Next request gets refreshed 2-episode list
            r2 = await app.test_client().get("/tok/meta/series/kitsu:200.json")
            self.assertEqual(len((await r2.get_json())["meta"]["videos"]), 2)

    async def test_anizp_freshness_rules_and_route(self):
        clock = [dt.datetime(2026, 11, 30, 12, 0, 0)]
        self.enterContext(patch.object(fetchers, "_now_naive_utc", side_effect=lambda: clock[0]))

        airing_data = {
            "mappings": {"anilist_id": 500, "mal_id": 600},
            "episodes": {"1": {"airdate": "2026-11-20", "title": {"en": "Old Ep"}}},
        }
        updated_airing = {
            "mappings": {"anilist_id": 500, "mal_id": 600},
            "episodes": {"1": {"airdate": "2026-11-20", "title": {"en": "New Ep"}}},
        }
        # Store 7h-old airing record with 30-day expires_at
        self.db.anizp_meta_cache.insert_one(
            {
                "key": "al_500",
                "data": airing_data,
                "updated_at": clock[0] - dt.timedelta(hours=7),
                "expires_at": clock[0] + dt.timedelta(days=29),
            }
        )

        # Route level: refresh outlasts route budget -> mapper gets cached data, bg writes new data, response max-age=300
        gate = asyncio.Event()

        async def slow_anizp(*_a, **_kw):
            await gate.wait()
            return httpx.Response(200, json=updated_airing)

        client = AsyncMock()
        client.get.side_effect = slow_anizp
        app = Quart(__name__)
        app.register_blueprint(meta_route.meta_bp)
        user = {"uid": "u_az", "cast_source": "off"}
        access = SimpleNamespace(user=user, legacy=False, notice_only=False, has_notice=False)
        finished_kitsu = _kitsu_payload(kitsu_id="500", status="finished", ep_count=1, yt_id="abcDEF12345")

        with ExitStack() as stack:
            stack.enter_context(patch.object(fetchers, "get_client", return_value=client))
            stack.enter_context(patch.object(meta_route, "resolve_install", return_value=access))
            stack.enter_context(patch.object(meta_route, "is_valid_user_id", return_value=True))
            stack.enter_context(patch.object(meta_route, "resolve_external_ids", return_value=(None, None, None, False)))
            stack.enter_context(patch.object(meta_route, "resolve", AsyncMock(return_value=("600", "500"))))
            stack.enter_context(patch.object(meta_route, "fetch_kitsu_meta", AsyncMock(return_value=finished_kitsu)))
            stack.enter_context(patch.object(meta_route, "fetch_provider_overrides", AsyncMock(return_value=(None, None))))

            r1 = await app.test_client().get("/tok/meta/series/kitsu:500.json")
            b1 = await r1.get_json()
            self.assertEqual(b1["meta"]["videos"][0]["title"], "Old Ep")
            self.assertIn("max-age=300", r1.headers.get("Cache-Control", ""))

            # Personalized keeps shorter 60s tier
            user["skip_recap_episodes"] = True
            r_pers = await app.test_client().get("/tok/meta/series/kitsu:500.json")
            self.assertIn("max-age=60", r_pers.headers.get("Cache-Control", ""))
            user["skip_recap_episodes"] = False

            gate.set()
            await asyncio.sleep(0.05)

            # Fresh write keeps 30-day expires_at and bg refresh updated Mongo
            doc = self.db.anizp_meta_cache.find_one({"key": "al_500"})
            self.assertEqual(doc["data"]["episodes"]["1"]["title"]["en"], "New Ep")
            self.assertEqual((doc["expires_at"] - doc["updated_at"]).days, 30)

        # Advance 7 hours -> 404 keeps positive record, error returns positive record
        clock[0] += dt.timedelta(hours=7)
        client.get.side_effect = None
        client.get.return_value = httpx.Response(404)
        with patch.object(fetchers, "get_client", return_value=client):
            res_404 = await fetchers.fetch_anizp_metadata(anilist_id="500")
            await asyncio.sleep(0.05)
        self.assertEqual(res_404["episodes"]["1"]["title"]["en"], "New Ep")
        self.assertEqual(self.db.anizp_meta_cache.find_one({"key": "al_500"})["data"]["episodes"]["1"]["title"]["en"], "New Ep")

        client.get.side_effect = httpx.RequestError("net")
        with patch.object(fetchers, "get_client", return_value=client):
            res_err = await fetchers.fetch_anizp_metadata(anilist_id="500")
            await asyncio.sleep(0.05)
        self.assertEqual(res_err["episodes"]["1"]["title"]["en"], "New Ep")

        # Finished show (>30 days old) stays fresh for 30 days
        self.db.anizp_meta_cache.update_one(
            {"key": "al_700"},
            {
                "$set": {
                    "key": "al_700",
                    "data": {"mappings": {"anilist_id": 700}, "episodes": {"1": {"airdate": "2020-01-01"}}},
                    "updated_at": clock[0] - dt.timedelta(days=20),
                    "expires_at": clock[0] + dt.timedelta(days=10),
                }
            },
            upsert=True,
        )
        client.get.reset_mock()
        with patch.object(fetchers, "get_client", return_value=client):
            await fetchers.fetch_anizp_metadata(anilist_id="700")
        client.get.assert_not_called()

        # Positive fetch after cached miss clears is_miss on main and alias keys
        self.db.anizp_meta_cache.update_many(
            {"key": {"$in": ["al_800", "mal_801"]}},
            {"$set": {"data": {}, "is_miss": True, "expires_at": clock[0] - dt.timedelta(minutes=1)}},
            upsert=True,
        )
        self.db.anizp_meta_cache.update_one({"key": "al_800"}, {"$set": {"is_miss": True, "data": {}, "expires_at": clock[0] - dt.timedelta(minutes=1)}}, upsert=True)
        self.db.anizp_meta_cache.update_one({"key": "mal_801"}, {"$set": {"is_miss": True, "data": {}, "expires_at": clock[0] - dt.timedelta(minutes=1)}}, upsert=True)
        client.get.side_effect = None
        client.get.return_value = httpx.Response(
            200, json={"mappings": {"anilist_id": 800, "mal_id": 801}, "episodes": {"1": {"airdate": "2020-01-01"}}}
        )
        with patch.object(fetchers, "get_client", return_value=client):
            await fetchers.fetch_anizp_metadata(anilist_id="800")
        self.assertNotIn("is_miss", self.db.anizp_meta_cache.find_one({"key": "al_800"}))
        self.assertNotIn("is_miss", self.db.anizp_meta_cache.find_one({"key": "mal_801"}))

        # Expired legacy record with usable data AND is_miss: true followed by 404 or error is kept and returned
        legacy_data = {"mappings": {"anilist_id": 900}, "episodes": {"1": {"airdate": "2020-01-01"}}}
        self.db.anizp_meta_cache.update_one(
            {"key": "al_900"},
            {"$set": {"key": "al_900", "data": legacy_data, "is_miss": True, "expires_at": clock[0] - dt.timedelta(hours=1)}},
            upsert=True,
        )
        client.get.return_value = httpx.Response(404)
        with patch.object(fetchers, "get_client", return_value=client):
            res_leg = await fetchers.fetch_anizp_metadata(anilist_id="900")
        self.assertEqual(res_leg, legacy_data)
        self.assertEqual(self.db.anizp_meta_cache.find_one({"key": "al_900"})["data"], legacy_data)
