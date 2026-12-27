import tests  # noqa: F401  isort: skip

import asyncio
import time
import unittest
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import mongomock

from app.api import anilist as anilist_api
from app.api import mal as mal_api
from app.factory import create_app
from app.routes import meta as meta_route
from app.routes.meta import headers as meta_headers
from app.routes.meta.headers import build_user_status_header
from app.services import db as root_db
from app.services.db import (
    db,
    get_user_anime_meta_status,
    kitsu_grants,
    save_user_anime_meta_status,
    update_user_watchlist_cache_progress,
)
from app.services.db import users as db_users
from app.services.db import watchlist as db_watchlist


def _make_b2_kitsu_anime(status: str = "finished", ep_count: int = 6) -> dict:
    return {
        "data": {
            "id": "10",
            "attributes": {
                "canonicalTitle": "B2 Test Anime",
                "titles": {"en": "B2 Test Anime"},
                "synopsis": "Show synopsis.",
                "status": status,
                "subtype": "TV",
                "episodeCount": ep_count,
                "posterImage": {"large": "https://media.kitsu.app/poster.jpg"},
            },
        }
    }


def _make_b2_anizp(ep_count: int = 6) -> dict:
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
        "mappings": {"kitsu_id": 10, "mal_id": 100, "anilist_id": 200},
        "episodes": episodes,
    }


class TestStatusAndProgress(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.app = create_app()
        self.db = mongomock.MongoClient()["anisync_b2"]
        self.users = self.db.get_collection("users")
        self.uid = "user_b2_test"
        meta_headers._meta_fallback_rate_limits.clear()

        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        for mod in (root_db, db_users, db_watchlist, kitsu_grants):
            if hasattr(mod, "db"):
                self.stack.enter_context(patch.object(mod, "db", self.db))
        for mod in (db_users, kitsu_grants):
            if hasattr(mod, "users_collection"):
                self.stack.enter_context(patch.object(mod, "users_collection", self.users))

    def _seed_user(self, **extra) -> dict:
        user = {
            "_id": self.uid,
            "uid": self.uid,
            "show_watched_tags": True,
            "show_tracking_in_synopsis": True,
            "spoiler_protection": "all",
            "show_filler_tags": False,
            "show_airing_in_synopsis": False,
            "show_page_links": False,
            **extra,
        }
        self.users.replace_one({"_id": self.uid}, user, upsert=True)
        return user

    async def _run_meta(self, user: dict, *, extra_patches=None):
        kitsu_data = _make_b2_kitsu_anime(ep_count=6)
        anizp_data = _make_b2_anizp(ep_count=6)
        access = SimpleNamespace(user=user, legacy=False, notice_only=False, has_notice=False)

        with ExitStack() as stack:
            stack.enter_context(patch.object(meta_route, "resolve_install", return_value=access))
            stack.enter_context(patch.object(meta_route, "resolve", AsyncMock(return_value=("100", "200"))))
            stack.enter_context(
                patch.object(meta_route, "resolve_external_ids", Mock(return_value=(None, None, None, False)))
            )
            stack.enter_context(patch.object(meta_route, "fetch_kitsu_meta", AsyncMock(return_value=kitsu_data)))
            stack.enter_context(patch.object(meta_route, "fetch_anizp_metadata", AsyncMock(return_value=anizp_data)))
            stack.enter_context(patch.object(meta_route, "fetch_cinemeta_metadata", AsyncMock(return_value={})))
            stack.enter_context(
                patch.object(meta_route, "fetch_provider_overrides", AsyncMock(return_value=(None, None)))
            )
            stack.enter_context(patch.object(meta_route, "get_afl_episode_types", return_value={}))
            stack.enter_context(patch.object(meta_route, "get_episode_schedule", return_value=[]))
            stack.enter_context(patch.object(meta_route, "get_show_details", AsyncMock(return_value={})))
            stack.enter_context(patch.object(meta_route, "get_mal_cast", AsyncMock(return_value=[])))
            stack.enter_context(patch.object(meta_route, "get_kitsu_cast", AsyncMock(return_value=[])))
            for p in extra_patches or []:
                stack.enter_context(p)
            async with self.app.test_request_context(f"/{self.uid}/meta/series/kitsu%3A10.json"):
                resp = await meta_route.handle_meta(self.uid, "series", "kitsu:10")
        return resp, (await resp.get_json())["meta"]

    def _assert_progress_consistency(self, meta: dict, expected_n: int, *, expect_header: bool, total_eps: int = 6):
        videos = meta["videos"]
        self.assertEqual(len(videos), total_eps)
        for v in videos:
            ep = v["episode"]
            if ep <= expected_n:
                self.assertTrue(v["title"].startswith("[Watched] "), f"Ep {ep} missing [Watched]: {v['title']}")
                self.assertEqual(v["overview"], f"Spoiler summary for episode {ep}")
                self.assertEqual(v["thumbnail"], f"https://media.kitsu.app/ep_{ep}.jpg")
            else:
                self.assertFalse(v["title"].startswith("[Watched] "), f"Ep {ep} unexpectedly watched: {v['title']}")
                self.assertEqual(v["overview"], "")
                self.assertIn("/blur/thumb.jpg?", v["thumbnail"])

        desc = meta.get("description") or ""
        if expect_header:
            self.assertIn(f"[Status: Watching • Progress: {expected_n}/{total_eps} Ep]", desc)
        else:
            self.assertNotIn("[Status:", desc)

    async def test_case_a_progress_from_db_cache(self):
        user = self._seed_user(mal_enabled=True, mal_access_token="tok-mal")
        db_watchlist.save_user_anime_meta_status(
            self.uid,
            status="watching",
            progress=3,
            total_episodes=6,
            score=0,
            mal_id="100",
            anilist_id="200",
            tracker="mal",
        )
        mal_mock = AsyncMock(side_effect=AssertionError("live MAL lookup should not run when cached"))
        _, meta = await self._run_meta(
            user,
            extra_patches=[patch.object(mal_api, "get_anime_details", mal_mock)],
        )
        self._assert_progress_consistency(meta, 3, expect_header=True)
        mal_mock.assert_not_awaited()

    async def test_case_b_progress_only_from_live_header_lookup(self):
        user = self._seed_user(mal_enabled=True, mal_access_token="tok-mal")
        mal_details = {
            "num_episodes": 6,
            "my_list_status": {"status": "watching", "num_episodes_watched": 4, "score": 0},
        }
        _, meta = await self._run_meta(
            user,
            extra_patches=[
                patch.object(root_db, "get_or_refresh_mal_token", AsyncMock(return_value="tok-mal")),
                patch.object(root_db, "reset_mal_error_counter", Mock()),
                patch.object(mal_api, "get_anime_details", AsyncMock(return_value=mal_details)),
            ],
        )
        self._assert_progress_consistency(meta, 4, expect_header=True)

    async def test_case_c_progress_only_from_lookup_kitsu_status(self):
        user = self._seed_user(kitsu_link_id="kl-b2", kitsu_user_id="555", kitsu_enabled=True)
        self.db.get_collection("kitsu_user_grants").insert_one({
            "_id": self.uid,
            "link_id": "kl-b2",
            "token_expired": False,
        })
        kitsu_entry = {
            "status": "current",
            "progress": 2,
            "anime": {"episodeCount": 6},
        }
        _, meta = await self._run_meta(
            user,
            extra_patches=[
                patch("app.services.kitsu_user_auth.call_with_kitsu_token", AsyncMock(return_value=kitsu_entry)),
            ],
        )
        self._assert_progress_consistency(meta, 2, expect_header=True)

    async def test_case_d_live_lookups_timeout_means_no_progress(self):
        user = self._seed_user(
            mal_enabled=True,
            mal_access_token="tok-mal",
            anilist_enabled=True,
            anilist_token="tok-al",
            anilist_id="999",
        )
        _, meta = await self._run_meta(
            user,
            extra_patches=[
                patch.object(root_db, "get_or_refresh_mal_token", AsyncMock(return_value="tok-mal")),
                patch.object(root_db, "is_anilist_in_cooldown", Mock(return_value=False)),
                patch.object(mal_api, "get_anime_details", AsyncMock(side_effect=TimeoutError())),
                patch.object(anilist_api, "_gql", AsyncMock(side_effect=TimeoutError())),
            ],
        )
        self._assert_progress_consistency(meta, 0, expect_header=False)

    async def test_slow_header_lookup_does_not_starve_enrichment_sources(self):
        user = self._seed_user(
            show_watched_tags=False,
            spoiler_protection="off",
            show_tracking_in_synopsis=True,
            metadata_provider="custom",
            meta_backdrop_provider="fanarttv",
            meta_episodes_provider="tvdb",
        )
        completed = set()

        async def slow_header(*args, **kwargs):
            await asyncio.sleep(2.0)
            return "[Status: Watching • Progress: 2/6 Ep]", None, False

        async def fake_fanart(*args, **kwargs):
            await asyncio.sleep(0.15)
            completed.add("fanart")
            return {"showbackground": [{"url": "https://fanart.example/bg.jpg", "likes": "10"}]}

        async def fake_tvdb_episodes(*args, **kwargs):
            await asyncio.sleep(0.15)
            completed.add("tvdb")
            return [{"seasonNumber": 1, "number": 1, "name": "TVDB Ep 1"}]

        async def fake_show_details(*args, **kwargs):
            await asyncio.sleep(0.15)
            completed.add("anilist_details")
            return {"genres": ["Action"], "studios": ["Studio B2"]}

        orig_map = meta_route.map_kitsu_to_stremio
        captured_kwargs = {}

        def spy_map(*args, **kwargs):
            captured_kwargs.update(kwargs)
            return orig_map(*args, **kwargs)

        start = time.monotonic()
        resp, meta = await self._run_meta(
            user,
            extra_patches=[
                patch.object(
                    meta_route, "resolve_external_ids", Mock(return_value=("tt1234567", "99999", None, False))
                ),
                patch.object(meta_route, "resolve_user_status", side_effect=slow_header),
                patch("app.services.fanart.fetch_fanart", side_effect=fake_fanart),
                patch("app.services.tvdb.fetch_tvdb_episodes", side_effect=fake_tvdb_episodes),
                patch.object(meta_route, "get_show_details", side_effect=fake_show_details),
                patch.object(meta_route, "map_kitsu_to_stremio", side_effect=spy_map),
            ],
        )
        elapsed = time.monotonic() - start

        self.assertEqual(completed, {"fanart", "tvdb", "anilist_details"})
        self.assertEqual(captured_kwargs["fanart_data"]["showbackground"][0]["url"], "https://fanart.example/bg.jpg")
        self.assertEqual(captured_kwargs["tvdb_episodes"][0]["name"], "TVDB Ep 1")
        self.assertEqual(captured_kwargs["show_details"]["studios"], ["Studio B2"])
        self.assertNotIn("[Status:", meta.get("description") or "")
        self.assertLess(elapsed, 2.0)
        self.assertEqual(resp.headers["Cache-Control"], "public, max-age=300, stale-while-revalidate=600")
        for t in list(meta_route._keep_alive):
            t.cancel()
        if meta_route._keep_alive:
            await asyncio.gather(*list(meta_route._keep_alive), return_exceptions=True)

    async def test_status_timeout_sets_degraded_short_cache(self):
        user = self._seed_user(
            show_watched_tags=False,
            spoiler_protection="off",
            show_tracking_in_synopsis=True,
        )
        resp, meta = await self._run_meta(
            user,
            extra_patches=[
                patch.object(meta_route, "resolve_user_status", AsyncMock(side_effect=TimeoutError())),
            ],
        )
        self.assertNotIn("[Status:", meta.get("description") or "")
        self.assertEqual(resp.headers["Cache-Control"], "public, max-age=300, stale-while-revalidate=600")

    async def test_parallel_header_lookups_prefer_mal_over_anilist_over_kitsu_and_save_only_winner(self):
        user = self._seed_user(
            show_watched_tags=True,
            spoiler_protection="all",
            show_tracking_in_synopsis=True,
            mal_enabled=True,
            mal_access_token="tok-mal",
            anilist_enabled=True,
            anilist_token="tok-al",
            anilist_id="999",
            kitsu_link_id="kl-b2",
            kitsu_user_id="555",
            kitsu_enabled=True,
        )
        self.db.get_collection("kitsu_user_grants").insert_one({
            "_id": self.uid,
            "link_id": "kl-b2",
            "token_expired": False,
        })

        async def slow_mal(*args, **kwargs):
            await asyncio.sleep(0.08)
            return {
                "num_episodes": 12,
                "my_list_status": {"status": "watching", "num_episodes_watched": 5, "score": 8},
            }

        async def fast_anilist(*args, **kwargs):
            await asyncio.sleep(0.01)
            return {
                "data": {
                    "MediaList": {
                        "status": "CURRENT",
                        "progress": 3,
                        "score": 7,
                        "media": {"episodes": 24},
                    }
                }
            }

        async def fast_kitsu(*args, **kwargs):
            await asyncio.sleep(0.01)
            return {"status": "current", "progress": 1, "anime": {"episodeCount": 6}}

        with (
            patch.object(root_db, "get_or_refresh_mal_token", AsyncMock(return_value="tok-mal")),
            patch.object(root_db, "reset_mal_error_counter", Mock()),
            patch.object(root_db, "is_anilist_in_cooldown", Mock(return_value=False)),
            patch.object(root_db, "reset_anilist_error_counter", Mock()),
            patch.object(mal_api, "get_anime_details", side_effect=slow_mal),
            patch.object(anilist_api, "_gql", side_effect=fast_anilist),
            patch("app.services.kitsu_user_auth.call_with_kitsu_token", side_effect=fast_kitsu),
            patch.object(
                root_db, "save_user_anime_meta_status", wraps=db_watchlist.save_user_anime_meta_status
            ) as save_meta_spy,
            patch.object(
                db_watchlist, "save_kitsu_anime_status", wraps=db_watchlist.save_kitsu_anime_status
            ) as save_kitsu_spy,
        ):
            hdr = await meta_headers.build_user_status_header(
                user, self.uid, mal_id="100", anilist_id="200", kitsu_id="10"
            )

        self.assertEqual(hdr, "[Status: Watching • Progress: 5/12 Ep • Your Rating: 8/10]")
        self.assertEqual(save_meta_spy.call_count, 1)
        self.assertEqual(save_meta_spy.call_args.kwargs["tracker"], "mal")
        save_kitsu_spy.assert_not_called()
        docs = list(self.db.get_collection("user_anime_status_cache").find({"uid": self.uid}))
        self.assertEqual(len(docs), 1)
        self.assertEqual(docs[0]["tracker"], "mal")
        self.assertEqual(docs[0]["progress"], 5)
        self.assertEqual(docs[0]["total_episodes"], 12)

    async def test_shielded_status_timeout_warms_cache_for_next_request(self):
        user = self._seed_user(
            show_watched_tags=False,
            spoiler_protection="off",
            show_tracking_in_synopsis=True,
            mal_enabled=True,
            mal_access_token="tok-mal",
        )
        release = asyncio.Event()
        mal_calls = 0

        async def slow_mal(*args, **kwargs):
            nonlocal mal_calls
            mal_calls += 1
            await release.wait()
            return {
                "num_episodes": 6,
                "my_list_status": {"status": "watching", "num_episodes_watched": 3, "score": 0},
            }

        with (
            patch.object(root_db, "get_or_refresh_mal_token", AsyncMock(return_value="tok-mal")),
            patch.object(root_db, "reset_mal_error_counter", Mock()),
            patch.object(mal_api, "get_anime_details", side_effect=slow_mal),
        ):
            resp1, meta1 = await self._run_meta(user)
            self.assertNotIn("[Status:", meta1.get("description") or "")
            self.assertEqual(resp1.headers["Cache-Control"], "public, max-age=300, stale-while-revalidate=600")
            self.assertTrue(meta_route._keep_alive)

            # Let the shielded background status task complete and populate the cache.
            release.set()
            await asyncio.gather(*list(meta_route._keep_alive), return_exceptions=True)

            # Request 2 is served warm from cache without another live MAL call.
            resp2, meta2 = await self._run_meta(user)
            self.assertIn("[Status: Watching • Progress: 3/6 Ep]", meta2.get("description") or "")
            self.assertEqual(mal_calls, 1)
            self.assertEqual(resp2.headers["Cache-Control"], "public, max-age=60, stale-while-revalidate=120")

    async def test_fast_mal_hit_skips_slow_anilist_and_kitsu(self):
        user = self._seed_user(
            mal_enabled=True,
            mal_access_token="tok-mal",
            anilist_enabled=True,
            anilist_token="tok-al",
            anilist_id="999",
            kitsu_link_id="kl-b2",
            kitsu_user_id="555",
            kitsu_enabled=True,
        )
        self.db.get_collection("kitsu_user_grants").insert_one({
            "_id": self.uid,
            "link_id": "kl-b2",
            "token_expired": False,
        })

        async def fast_mal(*args, **kwargs):
            await asyncio.sleep(0.02)
            return {
                "num_episodes": 12,
                "my_list_status": {"status": "watching", "num_episodes_watched": 5, "score": 0},
            }

        async def hanging(*args, **kwargs):
            await asyncio.sleep(2.0)
            return {}

        al_mock = AsyncMock(side_effect=hanging)
        kitsu_mock = AsyncMock(side_effect=hanging)
        with (
            patch.object(root_db, "get_or_refresh_mal_token", AsyncMock(return_value="tok-mal")),
            patch.object(root_db, "reset_mal_error_counter", Mock()),
            patch.object(root_db, "is_anilist_in_cooldown", Mock(return_value=False)),
            patch.object(mal_api, "get_anime_details", side_effect=fast_mal),
            patch.object(anilist_api, "_gql", al_mock),
            patch("app.services.kitsu_user_auth.call_with_kitsu_token", kitsu_mock),
        ):
            start = time.monotonic()
            hdr, chosen, failed = await meta_headers.resolve_user_status(
                user, self.uid, mal_id="100", anilist_id="200", kitsu_id="10"
            )
            elapsed = time.monotonic() - start

        self.assertEqual(hdr, "[Status: Watching • Progress: 5/12 Ep]")
        self.assertEqual(chosen["tracker"], "mal")
        self.assertFalse(failed)
        self.assertLess(elapsed, 0.4)
        al_mock.assert_not_called()
        kitsu_mock.assert_not_called()

    async def test_mal_miss_anilist_hit_beats_faster_kitsu_hit(self):
        user = self._seed_user(
            mal_enabled=True,
            mal_access_token="tok-mal",
            anilist_enabled=True,
            anilist_token="tok-al",
            anilist_id="999",
            kitsu_link_id="kl-b2",
            kitsu_user_id="555",
            kitsu_enabled=True,
        )
        self.db.get_collection("kitsu_user_grants").insert_one({
            "_id": self.uid,
            "link_id": "kl-b2",
            "token_expired": False,
        })

        async def mal_miss(*args, **kwargs):
            await asyncio.sleep(0.02)
            return {"num_episodes": 12}

        async def slower_anilist(*args, **kwargs):
            await asyncio.sleep(0.08)
            return {
                "data": {
                    "MediaList": {
                        "status": "CURRENT",
                        "progress": 4,
                        "score": 0,
                        "media": {"episodes": 12},
                    }
                }
            }

        async def faster_kitsu(*args, **kwargs):
            await asyncio.sleep(0.01)
            return {"status": "current", "progress": 1, "anime": {"episodeCount": 6}}

        with (
            patch.object(root_db, "get_or_refresh_mal_token", AsyncMock(return_value="tok-mal")),
            patch.object(root_db, "reset_mal_error_counter", Mock()),
            patch.object(root_db, "is_anilist_in_cooldown", Mock(return_value=False)),
            patch.object(root_db, "reset_anilist_error_counter", Mock()),
            patch.object(mal_api, "get_anime_details", side_effect=mal_miss),
            patch.object(anilist_api, "_gql", side_effect=slower_anilist),
            patch("app.services.kitsu_user_auth.call_with_kitsu_token", side_effect=faster_kitsu),
            patch.object(
                db_watchlist, "save_kitsu_anime_status", wraps=db_watchlist.save_kitsu_anime_status
            ) as save_kitsu_spy,
        ):
            hdr, chosen, failed = await meta_headers.resolve_user_status(
                user, self.uid, mal_id="100", anilist_id="200", kitsu_id="10"
            )

        self.assertEqual(hdr, "[Status: Watching • Progress: 4/12 Ep]")
        self.assertEqual(chosen["tracker"], "anilist")
        self.assertEqual(chosen["progress"], 4)
        self.assertEqual(chosen["total_episodes"], 12)
        self.assertFalse(failed)
        save_kitsu_spy.assert_not_called()
        docs = list(self.db.get_collection("user_anime_status_cache").find({"uid": self.uid}))
        self.assertEqual(len(docs), 1)
        self.assertEqual(docs[0]["tracker"], "anilist")

    async def test_handle_meta_mal_and_kitsu_linked_mal_wins_and_single_rate_limit(self):
        user = self._seed_user(
            show_watched_tags=True,
            show_tracking_in_synopsis=True,
            spoiler_protection="all",
            mal_enabled=True,
            mal_access_token="tok-mal",
            kitsu_link_id="kl-b2",
            kitsu_user_id="555",
            kitsu_enabled=True,
        )
        self.db.get_collection("kitsu_user_grants").insert_one({
            "_id": self.uid,
            "link_id": "kl-b2",
            "token_expired": False,
        })
        mal_details = {
            "num_episodes": 6,
            "my_list_status": {"status": "watching", "num_episodes_watched": 5, "score": 0},
        }
        kitsu_mock = AsyncMock(return_value={"status": "current", "progress": 1, "anime": {"episodeCount": 6}})
        _, meta = await self._run_meta(
            user,
            extra_patches=[
                patch.object(root_db, "get_or_refresh_mal_token", AsyncMock(return_value="tok-mal")),
                patch.object(root_db, "reset_mal_error_counter", Mock()),
                patch.object(mal_api, "get_anime_details", AsyncMock(return_value=mal_details)),
                patch("app.services.kitsu_user_auth.call_with_kitsu_token", kitsu_mock),
            ],
        )
        self._assert_progress_consistency(meta, 5, expect_header=True)
        kitsu_mock.assert_not_called()
        self.assertEqual(len(meta_headers._meta_fallback_rate_limits[self.uid]), 1)

    async def test_all_trackers_internal_error_uses_short_degraded_cache(self):
        user = self._seed_user(
            show_watched_tags=False,
            spoiler_protection="off",
            show_tracking_in_synopsis=True,
            mal_enabled=True,
            mal_access_token="tok-mal",
            anilist_enabled=True,
            anilist_token="tok-al",
            anilist_id="999",
        )
        resp, meta = await self._run_meta(
            user,
            extra_patches=[
                patch.object(root_db, "get_or_refresh_mal_token", AsyncMock(return_value="tok-mal")),
                patch.object(root_db, "is_anilist_in_cooldown", Mock(return_value=False)),
                patch.object(mal_api, "get_anime_details", AsyncMock(side_effect=RuntimeError("mal 500"))),
                patch.object(anilist_api, "_gql", AsyncMock(side_effect=RuntimeError("anilist 500"))),
            ],
        )
        self.assertNotIn("[Status:", meta.get("description") or "")
        self.assertEqual(resp.headers["Cache-Control"], "public, max-age=300, stale-while-revalidate=600")

    async def test_need_progress_and_show_tracking_combinations(self):
        # 1. need_progress=False + show_tracking=True -> watched_progress stays 0, canonical_total_episodes set
        user_track_only = self._seed_user(
            show_watched_tags=False,
            show_filler_tags=False,
            spoiler_protection="off",
            show_tracking_in_synopsis=True,
            mal_enabled=True,
            mal_access_token="tok-mal",
        )
        orig_map = meta_route.map_kitsu_to_stremio
        captured_a = {}

        def spy_map_a(*args, **kwargs):
            captured_a.update(kwargs)
            return orig_map(*args, **kwargs)

        mal_details = {
            "num_episodes": 12,
            "my_list_status": {"status": "watching", "num_episodes_watched": 4, "score": 0},
        }
        _, meta_a = await self._run_meta(
            user_track_only,
            extra_patches=[
                patch.object(root_db, "get_or_refresh_mal_token", AsyncMock(return_value="tok-mal")),
                patch.object(root_db, "reset_mal_error_counter", Mock()),
                patch.object(mal_api, "get_anime_details", AsyncMock(return_value=mal_details)),
                patch.object(meta_route, "map_kitsu_to_stremio", side_effect=spy_map_a),
            ],
        )
        self.assertEqual(captured_a["watched_progress"], 0)
        self.assertEqual(captured_a["canonical_total_episodes"], 12)
        self.assertIn("[Status: Watching • Progress: 4/12 Ep]", meta_a.get("description") or "")

        # 2. need_progress=True + show_tracking=False -> uses standalone lookup_kitsu_status, normalizes 0 -> None
        self.db.get_collection("user_anime_status_cache").delete_many({"uid": self.uid})
        meta_headers._meta_fallback_rate_limits.clear()
        user_kitsu_only = self._seed_user(
            show_watched_tags=True,
            show_filler_tags=False,
            spoiler_protection="off",
            show_tracking_in_synopsis=False,
            kitsu_link_id="kl-b2",
            kitsu_user_id="555",
            kitsu_enabled=True,
        )
        self.db.get_collection("kitsu_user_grants").insert_one({
            "_id": self.uid,
            "link_id": "kl-b2",
            "token_expired": False,
        })
        captured_b = {}

        def spy_map_b(*args, **kwargs):
            captured_b.update(kwargs)
            return orig_map(*args, **kwargs)

        kitsu_entry = {"status": "current", "progress": 2, "anime": {"episodeCount": 0}}
        with patch.object(meta_route, "lookup_kitsu_status", wraps=meta_headers.lookup_kitsu_status) as lookup_spy:
            _, meta_b = await self._run_meta(
                user_kitsu_only,
                extra_patches=[
                    patch("app.services.kitsu_user_auth.call_with_kitsu_token", AsyncMock(return_value=kitsu_entry)),
                    patch.object(meta_route, "map_kitsu_to_stremio", side_effect=spy_map_b),
                ],
            )
        lookup_spy.assert_awaited_once()
        self.assertEqual(captured_b["watched_progress"], 2)
        self.assertIsNone(captured_b["canonical_total_episodes"])
        self.assertNotIn("[Status:", meta_b.get("description") or "")

    def _seed_kitsu_only_user(self):
        self.db.get_collection("user_anime_status_cache").delete_many({"uid": self.uid})
        meta_headers._meta_fallback_rate_limits.clear()
        user = self._seed_user(
            show_watched_tags=True,
            show_filler_tags=False,
            spoiler_protection="off",
            show_tracking_in_synopsis=False,
            kitsu_link_id="kl-b2",
            kitsu_user_id="555",
            kitsu_enabled=True,
        )
        self.db.get_collection("kitsu_user_grants").replace_one(
            {"_id": self.uid}, {"_id": self.uid, "link_id": "kl-b2", "token_expired": False}, upsert=True,
        )
        return user

    async def test_kitsu_only_lookup_error_uses_short_degraded_cache(self):
        user = self._seed_kitsu_only_user()
        resp, meta = await self._run_meta(
            user,
            extra_patches=[
                patch(
                    "app.services.kitsu_user_auth.call_with_kitsu_token",
                    AsyncMock(side_effect=RuntimeError("kitsu 500")),
                ),
            ],
        )
        self.assertFalse(any("[Watched]" in (v.get("title") or "") for v in meta["videos"]))
        self.assertEqual(resp.headers["Cache-Control"], "public, max-age=300, stale-while-revalidate=600")

    async def test_rate_limited_kitsu_lookup_uses_short_degraded_cache(self):
        user = self._seed_kitsu_only_user()
        now = time.time()
        meta_headers._meta_fallback_rate_limits[str(user["uid"])] = [now] * meta_headers._FALLBACK_RATE_LIMIT
        kitsu_call = AsyncMock(return_value={"status": "current", "progress": 3, "anime": {"episodeCount": 6}})
        resp, _ = await self._run_meta(
            user, extra_patches=[patch("app.services.kitsu_user_auth.call_with_kitsu_token", kitsu_call)],
        )
        kitsu_call.assert_not_awaited()
        self.assertEqual(resp.headers["Cache-Control"], "public, max-age=300, stale-while-revalidate=600")

    async def test_rate_limited_header_lookup_reports_failure(self):
        user = self._seed_user(show_tracking_in_synopsis=True, mal_enabled=True, mal_access_token="tok-mal")
        meta_headers._meta_fallback_rate_limits[str(user["uid"])] = [time.time()] * meta_headers._FALLBACK_RATE_LIMIT
        self.db.get_collection("user_anime_status_cache").delete_many({"uid": self.uid})
        header, chosen, failed = await meta_headers.resolve_user_status(user, self.uid, mal_id="100")
        self.assertIsNone(header)
        self.assertIsNone(chosen)
        self.assertTrue(failed)

    async def test_kitsu_only_progress_is_capped_at_episode_total(self):
        user = self._seed_kitsu_only_user()
        captured = {}
        orig_map = meta_route.map_kitsu_to_stremio

        def spy_map(*args, **kwargs):
            captured.update(kwargs)
            return orig_map(*args, **kwargs)

        kitsu_entry = {"status": "current", "progress": 9, "anime": {"episodeCount": 6}}
        await self._run_meta(
            user,
            extra_patches=[
                patch("app.services.kitsu_user_auth.call_with_kitsu_token", AsyncMock(return_value=kitsu_entry)),
                patch.object(meta_route, "map_kitsu_to_stremio", side_effect=spy_map),
            ],
        )
        self.assertEqual(captured["watched_progress"], 6)
        self.assertEqual(captured["canonical_total_episodes"], 6)


class TestSavedStatus(unittest.IsolatedAsyncioTestCase):
    def tearDown(self):
        try:
            db.get_collection("user_anime_status_cache").delete_many({"uid": {"$regex": "^(test_|usr_)"}})
            db.get_collection("user_watchlist_cache").delete_many({"uid": {"$regex": "^(test_|usr_)"}})
        except Exception:
            pass

    def test_manifest_token_alias_resolution_and_dedicated_cache(self):
        """Verify get_user_anime_meta_status resolves manifest_token alias and checks user_anime_status_cache
        without corrupting user_watchlist_cache.
        """
        uid = "usr_alias_test_999"
        manifest_token = "mt_alias_token_888"

        mock_user = {
            "uid": uid,
            "manifest_token": manifest_token,
        }

        # Clean up test records
        try:
            db.get_collection("user_anime_status_cache").delete_many({"uid": uid})
            db.get_collection("user_watchlist_cache").delete_many({"uid": uid})
        except Exception:
            pass

        with patch("app.services.db.users.get_user", return_value=mock_user):
            # 1. Populate dedicated on-demand cache under canonical UID
            save_user_anime_meta_status(
                uid,
                status="completed",
                progress=24,
                total_episodes=24,
                score=9.5,
                mal_id="9253",
                tracker="mal",
            )

            # 2. Query using manifest_token (as sent by Stremio URL)
            status_info = get_user_anime_meta_status(manifest_token, mal_id="9253")
            self.assertIsNotNone(status_info)
            self.assertEqual(status_info["status"], "completed")
            self.assertEqual(status_info["progress"], 24)
            self.assertEqual(status_info["score"], 9.5)

            # 3. Assert user_watchlist_cache was NOT touched or corrupted
            catalog_cache = db.get_collection("user_watchlist_cache").find_one({"uid": uid})
            self.assertIsNone(catalog_cache)

        # Cleanup
        try:
            db.get_collection("user_anime_status_cache").delete_many({"uid": uid})
        except Exception:
            pass

    async def test_on_demand_tracker_fallback(self):
        """Verify build_user_status_header fetches tracker details when cache is empty and caches result."""
        uid = "usr_fallback_test_111"
        mock_user = {
            "uid": uid,
            "mal_enabled": True,
            "mal_access_token": "test_token",
        }

        try:
            db.get_collection("user_anime_status_cache").delete_many({"uid": uid})
            db.get_collection("user_watchlist_cache").delete_many({"uid": uid})
        except Exception:
            pass

        mock_mal_details = {
            "id": 9253,
            "title": "Steins;Gate",
            "num_episodes": 24,
            "my_list_status": {
                "status": "completed",
                "num_episodes_watched": 24,
                "score": 10,
            },
        }

        with patch("app.services.db.users.get_user", return_value=mock_user), \
             patch("app.services.db.get_user_anime_meta_status", return_value=None), \
             patch("app.api.mal.get_anime_details", AsyncMock(return_value=mock_mal_details)), \
             patch("app.services.db.get_or_refresh_mal_token", AsyncMock(return_value="refreshed_token")), \
             patch("app.services.db.reset_mal_error_counter"):

            hdr = await build_user_status_header(mock_user, uid, mal_id="9253", anilist_id=None, simkl_id=None)
            self.assertEqual(hdr, "[Status: Completed • Progress: 24/24 Ep • Your Rating: 10/10]")

        try:
            db.get_collection("user_anime_status_cache").delete_many({"uid": uid})
        except Exception:
            pass

    def test_cross_tracker_priority_mal_over_anilist(self):
        """Verify that when a user has multiple trackers cached with different statuses,
        MAL takes deterministic precedence over AniList and Simkl.
        """
        from unittest.mock import MagicMock
        uid = "usr_priority_test_555"
        mock_user = {"uid": uid}

        # Mock cache documents for MAL and AniList
        mal_doc = {
            "uid": uid,
            "tracker": "mal",
            "status": "completed",
            "data": [
                {
                    "node": {
                        "id": 9253,
                        "title": "Steins;Gate",
                        "num_episodes": 24,
                        "my_list_status": {"status": "completed", "num_episodes_watched": 24, "score": 10},
                    }
                }
            ],
        }
        anilist_doc = {
            "uid": uid,
            "tracker": "anilist",
            "status": "watching",
            "data": {
                "lists": [
                    {
                        "entries": [
                            {
                                "status": "CURRENT",
                                "progress": 15,
                                "score": 80,
                                "media": {"id": 9253, "idMal": 9253, "episodes": 24},
                            }
                        ]
                    }
                ]
            },
        }

        # Return documents in AniList-first order to verify sorting priority works
        mock_docs = [anilist_doc, mal_doc]

        with patch("app.services.db.users.get_user", return_value=mock_user), \
             patch("app.services.db.watchlist.db.get_collection") as mock_get_col:
            # When querying user_anime_status_cache, return None
            # When querying user_watchlist_cache, return mock_docs
            col_mock = MagicMock()
            col_mock.find_one.return_value = None
            col_mock.find.return_value = mock_docs
            mock_get_col.return_value = col_mock

            status_info = get_user_anime_meta_status(uid, mal_id="9253")
            self.assertIsNotNone(status_info)
            # MAL should win: status completed, progress 24, score 10
            self.assertEqual(status_info["status"], "completed")
            self.assertEqual(status_info["progress"], 24)
            self.assertEqual(status_info["score"], 10)

    def test_scrobble_does_not_overwrite_completed_status(self):
        """Verify that a scrobble progress update does NOT overwrite completed or dropped
        status to 'watching' in user_anime_status_cache.
        """
        uid = "usr_scrobble_guard_test"
        mock_user = {"uid": uid}

        # Clear test entries
        try:
            db.get_collection("user_anime_status_cache").delete_many({"uid": uid})
        except Exception:
            pass

        with patch("app.services.db.users.get_user", return_value=mock_user):
            # Save completed anime
            save_user_anime_meta_status(
                uid,
                status="completed",
                progress=24,
                total_episodes=24,
                score=10,
                mal_id="9253",
                tracker="mal",
            )

            # Stray scrobble arrives at episode 25 (e.g. post-credits)
            update_user_watchlist_cache_progress(uid, episode=25, mal_id="9253")

            doc = db.get_collection("user_anime_status_cache").find_one({"uid": uid, "mal_id": "9253"})
            self.assertIsNotNone(doc)
            # Status must STILL be completed, not overwritten to watching
            self.assertEqual(doc["status"], "completed")

        try:
            db.get_collection("user_anime_status_cache").delete_many({"uid": uid})
        except Exception:
            pass

    def test_save_user_anime_meta_status_multi_id_upsert(self):
        """Verify that saving when fewer IDs were initially known updates the existing doc
        instead of creating a duplicate document when new IDs are resolved.
        """
        uid = "usr_multi_id_test"
        mock_user = {"uid": uid}

        try:
            db.get_collection("user_anime_status_cache").delete_many({"uid": uid})
        except Exception:
            pass

        with patch("app.services.db.users.get_user", return_value=mock_user):
            # 1. First save only has anilist_id
            save_user_anime_meta_status(
                uid,
                status="completed",
                progress=12,
                total_episodes=12,
                score=8.5,
                anilist_id="21034",
                tracker="anilist",
            )

            # 2. Second save arrives with BOTH mal_id and anilist_id
            save_user_anime_meta_status(
                uid,
                status="completed",
                progress=12,
                total_episodes=12,
                score=9.0,
                mal_id="30831",
                anilist_id="21034",
                tracker="mal",
            )

            # Must have only 1 document in cache, not 2
            docs = list(db.get_collection("user_anime_status_cache").find({"uid": uid}))
            self.assertEqual(len(docs), 1)
            # Must preserve both IDs
            self.assertEqual(docs[0]["mal_id"], "30831")
            self.assertEqual(docs[0]["anilist_id"], "21034")
            self.assertEqual(docs[0]["score"], 9.0)

        try:
            db.get_collection("user_anime_status_cache").delete_many({"uid": uid})
        except Exception:
            pass

    def test_save_preserves_ids_not_in_current_save(self):
        """If a save arrives with only anilist_id, the previously-cached mal_id must be preserved."""
        uid = "usr_id_preserve_test"
        mock_user = {"uid": uid}

        with patch("app.services.db.users.get_user", return_value=mock_user):
            # First save: both IDs
            save_user_anime_meta_status(
                uid,
                status="completed",
                progress=12,
                total_episodes=12,
                score=9.0,
                mal_id="30831",
                anilist_id="21034",
                tracker="mal",
            )
            # Second save: same anime, only anilist_id resolved
            save_user_anime_meta_status(
                uid,
                status="completed",
                progress=12,
                total_episodes=12,
                score=9.0,
                anilist_id="21034",
                tracker="mal",
            )

            doc = db.get_collection("user_anime_status_cache").find_one({"uid": uid})
            self.assertIsNotNone(doc)
            self.assertEqual(doc["mal_id"], "30831", "mal_id must not be overwritten to None")
            self.assertEqual(doc["anilist_id"], "21034")
