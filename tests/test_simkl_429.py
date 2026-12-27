"""Unit tests for Simkl per-user 429 pauses, budget guard, and empty-row notice."""
import tests  # noqa: F401  isort: skip

import asyncio
import time
import unittest
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import mongomock

from app.api import simkl as simkl_api
from app.routes.catalog.watchlist import common as watchlist_common
from app.routes.catalog.watchlist.combined import handler as combined_handler
from app.routes.catalog.watchlist import simkl as simkl_catalog
from app.routes.install_access import SIMKL_PAUSED_NOTICE_ID, InstallAccess
from app.services import simkl_auth, simkl_library, simkl_scrobble, simkl_service, watched_push
from app.services.db import tokens as db_tokens
from app.services.watched_titles import PushResult


def _mock_response(status_code: int, *, headers: dict | None = None, json_body: dict | list | None = None) -> httpx.Response:
    req = httpx.Request("GET", "https://api.simkl.com/sync/activities")
    kwargs: dict = {"request": req, "headers": headers or {}}
    if json_body is not None:
        kwargs["json"] = json_body
    return httpx.Response(status_code, **kwargs)


class TestSimklRateLimitHelpers(unittest.TestCase):
    def setUp(self):
        self.db = mongomock.MongoClient().db
        self.users = self.db.users
        self.users.insert_one({"uid": "u1", "simkl_id": "1001"})

    def test_parse_retry_after_seconds_and_http_date(self):
        now = datetime(2026, 12, 21, 12, 0, 0, tzinfo=UTC)
        self.assertEqual(simkl_api.parse_retry_after("3600", now=now), 3600)
        self.assertEqual(
            simkl_api.parse_retry_after("Mon, 21 Dec 2026 14:30:00 GMT", now=now),
            9000,
        )
        self.assertIsNone(simkl_api.parse_retry_after("not-a-date", now=now))
        self.assertIsNone(simkl_api.parse_retry_after(None, now=now))

    def test_pause_default_cap_and_max_never_shortens(self):
        with patch.object(db_tokens, "users_collection", self.users):
            # Missing header -> 15 min default
            u_default = db_tokens.set_simkl_rate_limited("u1", "1001", None, error_code="user_limit_exceeded", remaining=0)
            self.assertAlmostEqual(u_default - time.time(), 15 * 60, delta=5)

            # Cap at 24 h
            u_cap = db_tokens.set_simkl_rate_limited("u1", "1001", 48 * 3600)
            self.assertAlmostEqual(u_cap - time.time(), 24 * 3600, delta=5)

            # Shorter Retry-After must NOT shorten an existing later pause ($max)
            db_tokens.set_simkl_rate_limited("u1", "1001", 600)
            stored = db_tokens.simkl_pause_until("u1")
            self.assertIsNotNone(stored)
            self.assertGreater(stored - time.time(), 23 * 3600)

    def test_pause_tied_to_simkl_id(self):
        with patch.object(db_tokens, "users_collection", self.users):
            db_tokens.set_simkl_rate_limited("u1", "1001", 3600)
            self.assertIsNotNone(db_tokens.simkl_pause_until("u1"))

            # Switching to another Simkl account ignores the pause
            self.users.update_one({"uid": "u1"}, {"$set": {"simkl_id": "2002"}})
            self.assertIsNone(db_tokens.simkl_pause_until("u1"))

            # Disconnecting and reconnecting the same Simkl account keeps the pause
            self.users.update_one({"uid": "u1"}, {"$unset": {"simkl_id": ""}})
            self.assertIsNone(db_tokens.simkl_pause_until("u1"))
            self.users.update_one({"uid": "u1"}, {"$set": {"simkl_id": "1001"}})
            self.assertIsNotNone(db_tokens.simkl_pause_until("u1"))

    def test_budget_thresholds_clear_and_expiry(self):
        with patch.object(db_tokens, "users_collection", self.users):
            # 100+ is not saved
            db_tokens.record_simkl_budget("u1", 250)
            doc = self.users.find_one({"uid": "u1"})
            self.assertNotIn("simkl_budget_remaining", doc)
            self.assertFalse(db_tokens.is_simkl_budget_low("u1"))

            # 50..99 is saved but not yet low
            db_tokens.record_simkl_budget("u1", 75)
            self.assertEqual(self.users.find_one({"uid": "u1"})["simkl_budget_remaining"], 75)
            self.assertFalse(db_tokens.is_simkl_budget_low("u1"))

            # Under 50 triggers low budget
            db_tokens.record_simkl_budget("u1", 40)
            self.assertTrue(db_tokens.is_simkl_budget_low("u1"))

            # Stale (>6 h) is ignored
            self.users.update_one({"uid": "u1"}, {"$set": {"simkl_budget_at": time.time() - 7 * 3600}})
            self.assertFalse(db_tokens.is_simkl_budget_low("u1"))

            # Fresh low value with past reset_at is ignored
            db_tokens.record_simkl_budget("u1", 20, reset_at=time.time() - 10)
            self.assertFalse(db_tokens.is_simkl_budget_low("u1"))

            # Fresh low value with future reset_at is active, then 100+ clears it
            db_tokens.record_simkl_budget("u1", 20, reset_at=time.time() + 3600)
            self.assertTrue(db_tokens.is_simkl_budget_low("u1"))
            db_tokens.record_simkl_budget("u1", 450)
            self.assertNotIn("simkl_budget_remaining", self.users.find_one({"uid": "u1"}))
            self.assertFalse(db_tokens.is_simkl_budget_low("u1"))


class TestSimklLibraryAndCaches(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = mongomock.MongoClient().db
        self.users = self.db.users
        self.lib_col = self.db.simkl_library_cache
        self.wl_col = self.db.user_watchlist_cache
        self.users.insert_one({"uid": "u1", "simkl_id": "1001", "simkl_access_token": "tok"})

    async def test_paused_returns_cached_or_raises_without_calling_simkl(self):
        with (
            patch.object(db_tokens, "users_collection", self.users),
            patch.object(simkl_library, "_collection", self.lib_col),
            patch.object(simkl_library, "_ensure_indexes"),
            patch.object(simkl_library, "call_with_simkl_token", new_callable=AsyncMock) as call_mock,
        ):
            db_tokens.set_simkl_rate_limited("u1", "1001", 3600)
            # No cache -> raises SimklLibraryRateLimitError immediately, zero Simkl calls
            with self.assertRaises(simkl_library.SimklLibraryRateLimitError):
                await simkl_library.get_simkl_library("u1", "tok")
            call_mock.assert_not_awaited()

            # With stale cache -> returns cached items without calling Simkl
            self.lib_col.insert_one({
                "_id": "u1",
                "format": simkl_library._FORMAT,
                "items": [{"status": "watching", "show": {"ids": {"simkl": 42}}}],
                "checked_at": simkl_library._now() - timedelta(hours=2),
            })
            items = await simkl_library.get_simkl_library("u1", "tok")
            self.assertEqual(len(items), 1)
            call_mock.assert_not_awaited()

    async def test_waiting_worker_and_uncached_fallback_skip_when_paused(self):
        with (
            patch.object(db_tokens, "users_collection", self.users),
            patch.object(simkl_library, "_collection", self.lib_col),
            patch.object(simkl_library, "_ensure_indexes"),
            patch.object(simkl_library, "call_with_simkl_token", new_callable=AsyncMock) as call_mock,
        ):
            db_tokens.set_simkl_rate_limited("u1", "1001", 3600)
            # _uncached must not call Simkl while paused
            with self.assertRaises(simkl_library.SimklLibraryRateLimitError):
                await simkl_library._uncached("u1", "tok")
            call_mock.assert_not_awaited()

            # Even if pause happens AFTER initial check (between claim and upstream call), skip Simkl
            self.users.update_one({"uid": "u1"}, {"$unset": {"simkl_rate_limited_until": ""}})
            orig_update = self.lib_col.update_one

            def claim_then_pause(*args, **kwargs):
                res = orig_update(*args, **kwargs)
                db_tokens.set_simkl_rate_limited("u1", "1001", 3600)
                return res

            with patch.object(self.lib_col, "update_one", side_effect=claim_then_pause):
                with self.assertRaises(simkl_library.SimklLibraryRateLimitError):
                    await simkl_library.get_simkl_library("u1", "tok")
            call_mock.assert_not_awaited()

    async def test_failed_call_never_overwrites_cached_list_but_real_empty_does(self):
        with (
            patch.object(db_tokens, "users_collection", self.users),
            patch.object(simkl_library, "_collection", self.lib_col),
            patch.object(simkl_library, "_ensure_indexes"),
            patch("app.services.db.db", self.db),
        ):
            # Seed both caches with real items
            good_items = [{"status": "watching", "show": {"ids": {"simkl": 7}, "title": "Test"}}]
            self.lib_col.insert_one({
                "_id": "u1",
                "format": simkl_library._FORMAT,
                "items": good_items,
                "checked_at": simkl_library._now() - timedelta(hours=1),
            })
            self.wl_col.insert_one({
                "uid": "u1",
                "tracker": "simkl",
                "status": "watching",
                "data": good_items,
                "fetched_at": datetime.now(UTC).replace(tzinfo=None) - timedelta(hours=1),
            })

            # Simulate 429 during refresh -> library cache keeps good_items, watchlist cache keeps good_items
            resp_429 = _mock_response(429, headers={"Retry-After": "1800"}, json_body={"error": "user_limit_exceeded"})
            err_429 = simkl_api.SimklRateLimitError(resp_429, retry_after=1800, error_code="user_limit_exceeded", remaining=0)
            with patch.object(simkl_library, "call_with_simkl_token", new_callable=AsyncMock, side_effect=err_429):
                got = await watchlist_common.get_cached_simkl_user_anime_list("u1", "tok", "watching")
            self.assertEqual(len(got), 1)
            self.assertEqual(len(self.lib_col.find_one({"_id": "u1"})["items"]), 1)
            self.assertEqual(len(self.wl_col.find_one({"uid": "u1", "tracker": "simkl"})["data"]), 1)

            # Clear pause and return a real empty list from Simkl -> saved cleanly
            self.users.update_one({"uid": "u1"}, {"$unset": {"simkl_rate_limited_until": ""}})
            with patch.object(simkl_library, "call_with_simkl_token", new_callable=AsyncMock, return_value=([], {"all": "2026-12-21T00:00:00Z"})):
                got = await watchlist_common.get_cached_simkl_user_anime_list("u1", "tok", "watching")
            self.assertEqual(got, [])
            self.assertEqual(self.lib_col.find_one({"_id": "u1"})["items"], [])
            self.assertEqual(self.wl_col.find_one({"uid": "u1", "tracker": "simkl"})["data"], [])

    async def test_budget_low_skips_catalog_but_allows_sync(self):
        with (
            patch.object(db_tokens, "users_collection", self.users),
            patch.object(simkl_library, "_collection", self.lib_col),
            patch.object(simkl_library, "_ensure_indexes"),
            patch.object(simkl_library, "call_with_simkl_token", new_callable=AsyncMock, return_value=([], {"all": "2026-12-21T00:00:00Z"})) as call_mock,
        ):
            db_tokens.record_simkl_budget("u1", 30)
            # Catalog read (respect_budget=True) skips Simkl
            with self.assertRaises(simkl_library.SimklLibraryRateLimitError):
                await simkl_library.get_simkl_library("u1", "tok", max_age=simkl_library.CATALOG_FRESH_FOR, respect_budget=True)
            call_mock.assert_not_awaited()

            # Sync read (respect_budget=False) still calls Simkl
            await simkl_library.get_simkl_library("u1", "tok", max_age=simkl_library._FRESH_FOR, respect_budget=False)
            call_mock.assert_awaited_once()

    async def test_five_minute_window_applies_to_fresh_and_claim(self):
        with (
            patch.object(db_tokens, "users_collection", self.users),
            patch.object(simkl_library, "_collection", self.lib_col),
            patch.object(simkl_library, "_ensure_indexes"),
            patch.object(simkl_library, "call_with_simkl_token", new_callable=AsyncMock, return_value=([], {"all": "2026-12-21T00:00:00Z"})) as call_mock,
        ):
            # Checked 2 minutes ago
            self.lib_col.insert_one({
                "_id": "u1",
                "format": simkl_library._FORMAT,
                "items": [{"status": "watching"}],
                "checked_at": simkl_library._now() - timedelta(minutes=2),
            })
            # Catalog read (5 min window): claims nothing, calls nothing
            items = await simkl_library.get_simkl_library("u1", "tok", max_age=simkl_library.CATALOG_FRESH_FOR, respect_budget=True)
            self.assertEqual(len(items), 1)
            call_mock.assert_not_awaited()

            # Sync read (1 min window): refreshes
            await simkl_library.get_simkl_library("u1", "tok", max_age=simkl_library._FRESH_FOR, respect_budget=False)
            call_mock.assert_awaited_once()


class TestSimklScrobbleAndHistory429(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = mongomock.MongoClient().db
        self.users = self.db.users
        self.users.insert_one({"uid": "u1", "simkl_id": "1001", "simkl_access_token": "tok"})

    async def test_scrobble_429_pauses_but_collision_does_not(self):
        with patch.object(db_tokens, "users_collection", self.users):
            # Collision (400 RATE_LIMIT) must NOT set daily pause
            async def raise_collision(_token):
                raise simkl_api.SimklScrobbleLimitedError(collision=True)

            with self.assertRaises(simkl_api.SimklScrobbleLimitedError):
                await simkl_auth.call_with_simkl_token("u1", raise_collision, token_hint="tok")
            self.assertIsNone(db_tokens.simkl_pause_until("u1"))

            # Real 429 scrobble sets the daily pause
            async def raise_429(_token):
                raise simkl_api.SimklScrobbleLimitedError(collision=False, retry_after=3600, error_code="user_limit_exceeded", remaining=0)

            with self.assertRaises(simkl_api.SimklScrobbleLimitedError):
                await simkl_auth.call_with_simkl_token("u1", raise_429, token_hint="tok")
            self.assertIsNotNone(db_tokens.simkl_pause_until("u1"))

    async def test_sync_history_and_scrobble_skip_quietly_while_paused(self):
        with patch.object(db_tokens, "users_collection", self.users):
            db_tokens.set_simkl_rate_limited("u1", "1001", 3600)
            user = {"uid": "u1", "simkl_id": "1001", "simkl_access_token": "tok", "simkl_enabled": True, "simkl_sync_progress": True}

            with patch.object(simkl_service, "call_with_simkl_token", new_callable=AsyncMock) as svc_mock:
                res = await simkl_service.sync_simkl_result(user, "1", "2", "3", 1, "series", True)
                self.assertEqual(res.reason, "rate limited")
                svc_mock.assert_not_awaited()

            ids = MagicMock(simkl_id="9", mal_id="2", anilist_id="3", kitsu_id="1")
            played = {"content_type": "series", "duration": 1400, "current_time": 1200, "threshold": 75, "parsed": {"episode": 1}}
            with patch.object(simkl_scrobble, "call_with_simkl_token", new_callable=AsyncMock) as scr_mock:
                res = await simkl_scrobble.sync_scrobble(user, ids, played, "stop", lambda _t: None)
                self.assertEqual(res.reason, "rate limited")
                scr_mock.assert_not_awaited()


class TestWatchedPushSimklPaused(unittest.TestCase):
    def setUp(self):
        self.db = mongomock.MongoClient().db
        self.grants_col = self.db.stremio_grants

    def test_poll_simkl_paused_sets_due_and_poll_without_failures_and_allows_events(self):
        now = datetime.now(UTC)
        pause_until = time.time() + 4 * 3600
        grant = {
            "_id": "u1",
            "watched_sync_enabled": True,
            "watched_request": "req1",
            "watched_poll_at": now - timedelta(minutes=1),
            "watched_events": {},
        }
        self.grants_col.insert_one(grant)

        result = PushResult(partial=True, retry=True, reasons={"simkl_paused"}, simkl_paused_until=pause_until)

        with (
            patch.object(watched_push, "grants", return_value=self.grants_col),
            patch.object(watched_push, "account_lock", return_value=MagicMock(__enter__=lambda s: None, __exit__=lambda s, *a: None)),
            patch.object(watched_push, "consent_scope", return_value={"_id": "u1"}),
        ):
            watched_push._finish("stremio", grant, "poll", result, "partial")

        saved = self.grants_col.find_one({"_id": "u1"})
        self.assertNotIn("watched_failures", saved)
        self.assertAlmostEqual(saved["watched_due_at"].replace(tzinfo=UTC).timestamp(), pause_until, delta=5)
        self.assertAlmostEqual(saved["watched_poll_at"].replace(tzinfo=UTC).timestamp(), pause_until, delta=5)

        # Now queue a new episode event for another tracker -> watched_due_at becomes now, poll_at stays in future -> events mode!
        row = {"kitsu_id": "55", "progress": 3, "contiguous": True, "token": "t1"}
        with (
            patch.object(watched_push, "grants", return_value=self.grants_col),
            patch.object(watched_push, "account_lock", return_value=MagicMock(__enter__=lambda s: None, __exit__=lambda s, *a: None)),
            patch.object(watched_push, "consent_scope", return_value={"_id": "u1"}),
            patch.object(watched_push, "available", side_effect=lambda p: p == "stremio"),
        ):
            scheduled = watched_push._queue_episode("u1", row)
        self.assertEqual(scheduled, ["stremio"])
        updated = self.grants_col.find_one({"_id": "u1"})
        self.assertLessEqual(updated["watched_due_at"].replace(tzinfo=UTC), datetime.now(UTC) + timedelta(seconds=2))
        self.assertGreater(updated["watched_poll_at"].replace(tzinfo=UTC), datetime.now(UTC) + timedelta(hours=3))


class TestSimklPausedNotice(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = mongomock.MongoClient().db
        self.users = self.db.users
        self.users.insert_one({"uid": "u1", "simkl_id": "1001", "simkl_access_token": "tok"})

    async def test_meta_route_answers_simkl_paused_notice(self):
        from quart import Quart

        from app.routes.meta import meta_bp

        app = Quart(__name__)
        app.register_blueprint(meta_bp)
        self.users.insert_one({"uid": "123456", "simkl_id": "1001", "simkl_access_token": "tok"})
        with patch.object(db_tokens, "users_collection", self.users):
            db_tokens.set_simkl_rate_limited("123456", "1001", 3 * 3600)
            access = InstallAccess(user={"uid": "123456", "simkl_id": "1001"})
            with patch("app.routes.meta.resolve_install", return_value=access):
                client = app.test_client()
                resp = await client.get(f"/123456/meta/series/{SIMKL_PAUSED_NOTICE_ID}.json")
                self.assertEqual(resp.status_code, 200)
                data = await resp.get_json()
                meta = data["meta"]
                self.assertEqual(meta["id"], SIMKL_PAUSED_NOTICE_ID)
                self.assertEqual(meta["name"], "Simkl 429 · back in ~3 h")
                self.assertNotIn("500", meta["description"])
                self.assertNotIn("daily", meta["description"].lower())
                self.assertEqual(meta["links"], [])
                self.assertEqual(resp.headers.get("Cache-Control"), "no-store")

    async def test_empty_paused_simkl_row_shows_notice_page_1_only_and_combined_with_other_items_does_not(self):
        from quart import Quart

        app = Quart(__name__)
        user = {
            "uid": "u1",
            "simkl_id": "1001",
            "simkl_access_token": "tok",
            "simkl_enabled": True,
            "mal_enabled": False,
            "anilist_enabled": False,
        }
        with patch.object(db_tokens, "users_collection", self.users):
            db_tokens.set_simkl_rate_limited("u1", "1001", 5 * 3600)
            async with app.test_request_context("/u1/catalog/anime/simkl_watching.json"):
                with patch.object(simkl_catalog, "get_cached_simkl_user_anime_list", new_callable=AsyncMock, side_effect=simkl_library.SimklLibraryRateLimitError):
                    resp_p1 = await simkl_catalog.handle_simkl_catalog(user, "u1", "anime", "simkl_watching", {})
                    data_p1 = await resp_p1.get_json()
                    self.assertEqual(len(data_p1["metas"]), 1)
                    self.assertEqual(data_p1["metas"][0]["id"], SIMKL_PAUSED_NOTICE_ID)
                    self.assertIn("~5 h", data_p1["metas"][0]["name"])

                    # Page 2 (skip=20) gets no notice
                    resp_p2 = await simkl_catalog.handle_simkl_catalog(user, "u1", "anime", "simkl_watching", {"skip": "20"})
                    data_p2 = await resp_p2.get_json()
                    self.assertEqual(data_p2["metas"], [])

            # Combined row with other tracker items gets NO notice
            async with app.test_request_context("/u1/catalog/anime/comb_watching.json"):
                with (
                    patch.object(combined_handler, "fetch_combined_tracker_lists", new_callable=AsyncMock, return_value=([], [], [])),
                    patch.object(combined_handler, "fetch_combined_kitsu_list", new_callable=AsyncMock, return_value=MagicMock(complete=True, entries=[])),
                    patch.object(combined_handler, "_render_combined_list", new_callable=AsyncMock, return_value=([{"id": "kitsu:1", "name": "Other"}], False)),
                ):
                    resp_comb_nonempty = await combined_handler.handle_combined_catalog(user, "u1", "anime", "comb_watching", {})
                    data_nonempty = await resp_comb_nonempty.get_json()
                    self.assertEqual([m["id"] for m in data_nonempty["metas"]], ["kitsu:1"])

                # Combined row empty while Simkl paused gets notice on page 1
                with (
                    patch.object(combined_handler, "fetch_combined_tracker_lists", new_callable=AsyncMock, return_value=([], [], [])),
                    patch.object(combined_handler, "fetch_combined_kitsu_list", new_callable=AsyncMock, return_value=MagicMock(complete=True, entries=[])),
                    patch.object(combined_handler, "_render_combined_list", new_callable=AsyncMock, return_value=([], False)),
                ):
                    resp_comb_empty = await combined_handler.handle_combined_catalog(user, "u1", "anime", "comb_watching", {})
                    data_empty = await resp_comb_empty.get_json()
                    self.assertEqual(len(data_empty["metas"]), 1)
                    self.assertEqual(data_empty["metas"][0]["id"], SIMKL_PAUSED_NOTICE_ID)


if __name__ == "__main__":
    unittest.main()


class TestPausedNoticeText(unittest.TestCase):
    def test_short_name_and_no_plan_numbers(self):
        import time as _t
        from app.routes.install_access import simkl_paused_meta

        now = _t.time()
        self.assertEqual(simkl_paused_meta(now + 3 * 3600 + 30)["name"], "Simkl 429 · back in ~3 h")
        self.assertEqual(simkl_paused_meta(now + 10 * 60 + 5)["name"], "Simkl 429 · back in ~10 min")
        self.assertEqual(simkl_paused_meta(None)["name"], "Simkl 429 · back soon")
        meta = simkl_paused_meta(now + 3600, landscape=True)
        self.assertEqual(meta["posterShape"], "landscape")
        self.assertIn("simkl_paused_landscape.jpg?v=5", meta["poster"])
        self.assertNotIn("configure", meta["description"].lower())


class TestReviewFixes(unittest.IsolatedAsyncioTestCase):
    """Fixes from the review."""

    def _lock(self):
        return MagicMock(__enter__=lambda s: None, __exit__=lambda s, *a: None)

    async def test_watched_history_read_ignores_budget_and_keeps_one_minute(self):
        from app.services.recommendations import history

        user = {"uid": "u1", "simkl_access_token": "tok"}
        lib = AsyncMock(return_value=[])
        with patch.object(simkl_library, "get_simkl_library", lib):
            await history._fetch_tracker_rows(user, "u1", for_watched=True)
            kwargs = lib.await_args.kwargs
            self.assertFalse(kwargs["respect_budget"])
            self.assertEqual(kwargs["max_age"], simkl_library.SYNC_FRESH_FOR)

            lib.reset_mock()
            await history._fetch_tracker_rows(user, "u1", for_watched=False)
            kwargs = lib.await_args.kwargs
            self.assertTrue(kwargs["respect_budget"])
            self.assertEqual(kwargs["max_age"], simkl_library.CATALOG_FRESH_FOR)

    def test_simkl_paused_with_other_unfinished_work_continues_without_failure(self):
        col = mongomock.MongoClient().db.stremio_grants
        now = datetime.now(UTC)
        pause_until = time.time() + 4 * 3600
        grant = {"_id": "u1", "watched_sync_enabled": True, "watched_request": "r", "watched_full": "f",
                 "watched_failures": 2, "watched_events": {}}
        col.insert_one(grant)
        result = PushResult(partial=True, retry=True, reasons={"simkl_paused", "metadata_pending"},
                            simkl_paused_until=pause_until)
        with (
            patch.object(watched_push, "grants", return_value=col),
            patch.object(watched_push, "account_lock", return_value=self._lock()),
            patch.object(watched_push, "consent_scope", return_value={"_id": "u1"}),
        ):
            watched_push._finish("stremio", grant, "full", result, "partial")
        saved = col.find_one({"_id": "u1"})
        self.assertNotIn("watched_failures", saved)
        self.assertEqual(saved["watched_full"], "f")  # the full import isn't done yet
        self.assertTrue(saved["watched_bypass"])
        due = saved["watched_due_at"].replace(tzinfo=UTC)
        self.assertLess(due, now + watched_push.CONTINUE_AFTER + timedelta(seconds=5))
        self.assertNotIn("watched_poll_at", saved)  # leftover work carries on in the same mode

    def test_simkl_paused_with_a_real_failure_still_backs_off(self):
        col = mongomock.MongoClient().db.stremio_grants
        grant = {"_id": "u1", "watched_sync_enabled": True, "watched_request": "r", "watched_events": {}}
        col.insert_one(grant)
        result = PushResult(partial=True, retry=True, reasons={"simkl_paused", "history_incomplete"},
                            simkl_paused_until=time.time() + 3600)
        with (
            patch.object(watched_push, "grants", return_value=col),
            patch.object(watched_push, "account_lock", return_value=self._lock()),
            patch.object(watched_push, "consent_scope", return_value={"_id": "u1"}),
        ):
            watched_push._finish("stremio", grant, "poll", result, "partial")
        self.assertEqual(col.find_one({"_id": "u1"})["watched_failures"], 1)

    def test_simkl_limits_reads_once(self):
        users = MagicMock()
        users.find_one.return_value = {
            "simkl_id": "1", "simkl_rate_limited_id": "1", "simkl_rate_limited_until": time.time() + 60,
            "simkl_budget_id": "1", "simkl_budget_remaining": 10, "simkl_budget_at": time.time(),
        }
        with patch.object(db_tokens, "users_collection", users):
            paused, low = db_tokens.simkl_limits("u1")
        self.assertIsNotNone(paused)
        self.assertTrue(low)
        users.find_one.assert_called_once()

    def test_pause_log_shows_short_uid_only(self):
        users = mongomock.MongoClient().db.users
        users.insert_one({"uid": "10000001abcdef", "simkl_id": "9"})
        with patch.object(db_tokens, "users_collection", users), self.assertLogs(db_tokens.logger, "WARNING") as logs:
            db_tokens.set_simkl_rate_limited("10000001abcdef", None, 60)
        self.assertIn("u:1000", logs.output[0])
        self.assertNotIn("10000001abcdef", logs.output[0])


class TestSecondReviewFixes(unittest.IsolatedAsyncioTestCase):
    """Fixes from the second review (full re-sync, pause races, lease recheck, budget writes)."""

    def _lock(self):
        return MagicMock(__enter__=lambda s: None, __exit__=lambda s, *a: None)

    def _finish(self, col, grant, mode, result):
        with (
            patch.object(watched_push, "grants", return_value=col),
            patch.object(watched_push, "account_lock", return_value=self._lock()),
            patch.object(watched_push, "consent_scope", return_value={"_id": "u1"}),
        ):
            watched_push._finish("stremio", grant, mode, result, "partial")
        return col.find_one({"_id": "u1"})

    @staticmethod
    def _ts(value):
        return value.replace(tzinfo=UTC).timestamp()

    def test_full_resync_paused_only_by_simkl_keeps_the_resync(self):
        col = mongomock.MongoClient().db.stremio_grants
        pause_until = time.time() + 4 * 3600
        grant = {"_id": "u1", "watched_request": "r", "watched_full": "f", "watched_events": {}}
        col.insert_one(dict(grant))
        saved = self._finish(col, grant, "full", PushResult(
            partial=True, retry=True, reasons={"simkl_paused"}, simkl_paused_until=pause_until))
        self.assertEqual(saved["watched_full"], "f")
        self.assertAlmostEqual(self._ts(saved["watched_full_after"]), pause_until, delta=5)
        self.assertAlmostEqual(self._ts(saved["watched_due_at"]), pause_until, delta=5)
        self.assertNotIn("watched_poll_at", saved)
        self.assertNotIn("watched_failures", saved)

    def test_full_resync_paused_with_events_lets_events_run_first(self):
        col = mongomock.MongoClient().db.stremio_grants
        now = datetime.now(UTC)
        pause_until = time.time() + 4 * 3600
        grant = {"_id": "u1", "watched_request": "r", "watched_full": "f",
                 "watched_events": {"55": {"token": "t", "progress": 3, "contiguous": True}}}
        col.insert_one(dict(grant))
        saved = self._finish(col, grant, "full", PushResult(
            partial=True, retry=True, reasons={"simkl_paused"}, simkl_paused_until=pause_until))
        self.assertLess(saved["watched_due_at"].replace(tzinfo=UTC), now + timedelta(seconds=5))
        # While paused the next run is events; the re-sync runs once the pause is over.
        self.assertEqual(watched_push._pick_mode(saved, now), "events")
        self.assertEqual(watched_push._pick_mode(saved, now + timedelta(hours=5)), "full")

    def test_events_run_keeps_the_waiting_resync_scheduled(self):
        col = mongomock.MongoClient().db.stremio_grants
        full_after = datetime.now(UTC) + timedelta(hours=3)
        grant = {"_id": "u1", "watched_request": "r", "watched_full": "f", "watched_full_after": full_after,
                 "watched_events": {"55": {"token": "t", "progress": 3, "contiguous": True}}}
        col.insert_one(dict(grant))
        saved = self._finish(col, grant, "events", PushResult())
        self.assertNotIn("55", saved.get("watched_events", {}))
        self.assertEqual(saved["watched_full"], "f")
        self.assertAlmostEqual(self._ts(saved["watched_due_at"]), full_after.timestamp(), delta=2)

    def test_finished_full_resync_clears_the_wait(self):
        col = mongomock.MongoClient().db.stremio_grants
        grant = {"_id": "u1", "watched_request": "r", "watched_full": "f",
                 "watched_full_after": datetime.now(UTC) - timedelta(minutes=1), "watched_events": {}}
        col.insert_one(dict(grant))
        saved = self._finish(col, grant, "full", PushResult())
        self.assertNotIn("watched_full", saved)
        self.assertNotIn("watched_full_after", saved)

    def test_poll_with_other_leftover_work_stays_a_poll(self):
        col = mongomock.MongoClient().db.stremio_grants
        now = datetime.now(UTC)
        grant = {"_id": "u1", "watched_request": "r", "watched_poll_at": now - timedelta(minutes=1),
                 "watched_events": {}}
        col.insert_one(dict(grant))
        saved = self._finish(col, grant, "poll", PushResult(
            partial=True, retry=True, reasons={"simkl_paused", "metadata_pending"},
            simkl_paused_until=time.time() + 3600))
        self.assertEqual(watched_push._pick_mode(saved, now + watched_push.CONTINUE_AFTER), "poll")

    def test_shorter_pause_never_replaces_a_longer_one(self):
        users = mongomock.MongoClient().db.users
        users.insert_one({"uid": "u1", "simkl_id": "1"})
        with patch.object(db_tokens, "users_collection", users):
            db_tokens.set_simkl_rate_limited("u1", "1", 3 * 3600)
            long_until = users.find_one({"uid": "u1"})["simkl_rate_limited_until"]
            db_tokens.set_simkl_rate_limited("u1", "1", 60)
            self.assertEqual(users.find_one({"uid": "u1"})["simkl_rate_limited_until"], long_until)
            users.update_one({"uid": "u1"}, {"$set": {"simkl_id": "2"}})
            db_tokens.set_simkl_rate_limited("u1", "2", 60)  # another account replaces it
            doc = users.find_one({"uid": "u1"})
            self.assertEqual(doc["simkl_rate_limited_id"], "2")
            self.assertLess(doc["simkl_rate_limited_until"], long_until)

    def test_racing_429s_keep_the_longer_pause(self):
        users = mongomock.MongoClient().db.users
        users.insert_one({"uid": "u1", "simkl_id": "1"})
        long_until = time.time() + 5 * 3600

        class Racing:
            calls = 0

            def update_one(self, *args, **kwargs):
                result = users.update_one(*args, **kwargs)
                Racing.calls += 1
                if Racing.calls == 1:
                    # Another worker stores a longer pause for the same account right now.
                    users.update_one({"uid": "u1"}, {"$set": {
                        "simkl_rate_limited_until": long_until, "simkl_rate_limited_id": "1"}})
                return result

            def find_one(self, *args, **kwargs):
                return users.find_one(*args, **kwargs)

        with patch.object(db_tokens, "users_collection", Racing()):
            db_tokens.set_simkl_rate_limited("u1", "1", 60)
        self.assertEqual(users.find_one({"uid": "u1"})["simkl_rate_limited_until"], long_until)

    async def test_429_after_account_switch_pauses_the_old_account(self):
        users = mongomock.MongoClient().db.users
        users.insert_one({"uid": "u1", "simkl_id": "old"})

        async def call(_token):
            users.update_one({"uid": "u1"}, {"$set": {"simkl_id": "new"}})  # switched mid-request
            raise simkl_api.SimklRateLimitError(_mock_response(429), retry_after=3600)

        with (
            patch.object(db_tokens, "users_collection", users),
            patch("app.services.db.get_or_refresh_simkl_token", AsyncMock(return_value="tok")),
            patch.object(simkl_auth, "simkl_version_for_token", return_value="v2"),
        ):
            with self.assertRaises(simkl_api.SimklRateLimitError):
                await simkl_auth.call_with_simkl_token("u1", call)
            self.assertEqual(users.find_one({"uid": "u1"})["simkl_rate_limited_id"], "old")
            self.assertIsNone(db_tokens.simkl_pause_until("u1"))

    async def test_write_waiting_on_lease_is_dropped_when_simkl_got_paused(self):
        from app.services import simkl_writes

        release = MagicMock()
        with (
            patch.object(simkl_writes, "wait_for_write_lease", AsyncMock(return_value="owner")),
            patch.object(simkl_writes, "release_write_lease", release),
            patch("app.services.db.tokens.simkl_pause_until", return_value=time.time() + 60),
        ):
            sent = False
            with self.assertRaises(simkl_writes.SimklWritePausedError):
                async with simkl_writes.simkl_write_lease({"uid": "u1", "simkl_id": "1"}):
                    sent = True
            self.assertFalse(sent)
            release.assert_called_once()
            self.assertTrue(issubclass(simkl_writes.SimklWritePausedError, simkl_writes.SimklWriteBusyError))

    def test_healthy_budget_replies_skip_repeat_writes(self):
        users = MagicMock()
        db_tokens._budget_cleared_at.clear()
        with patch.object(db_tokens, "users_collection", users):
            db_tokens.record_simkl_budget("u1", 400)
            db_tokens.record_simkl_budget("u1", 399)
            db_tokens.record_simkl_budget("u1", 398)
            self.assertEqual(users.update_one.call_count, 1)
            db_tokens.record_simkl_budget("u1", 40, simkl_id="1")  # low: saved
            db_tokens.record_simkl_budget("u1", 300)  # healthy again: cleared right away
            self.assertEqual(users.update_one.call_count, 3)
        db_tokens._budget_cleared_at.clear()

    async def test_library_switch_during_activity_or_list_request(self):
        for endpoint in ("get_activities", "get_user_anime_list"):
            with self.subTest(endpoint=endpoint):
                db = mongomock.MongoClient().db
                db.users.insert_one({"uid": "u1", "simkl_id": "old"})

                async def limited(token):
                    db.users.update_one({}, {"$set": {"simkl_id": "new"}})
                    raise simkl_api.SimklRateLimitError(_mock_response(429), retry_after=3600)

                with (
                    patch.object(db_tokens, "users_collection", db.users),
                    patch.object(simkl_library, "_collection", db.library),
                    patch.object(simkl_library, "_ensure_indexes"),
                    patch("app.services.db.get_or_refresh_simkl_token", AsyncMock(return_value="tok")),
                    patch.object(simkl_api, "get_activities", AsyncMock(return_value={"all": "now"})),
                    patch.object(simkl_api, endpoint, limited),
                ):
                    with self.assertRaises(simkl_library.SimklLibraryRateLimitError):
                        await simkl_library.get_simkl_library("u1", "tok")
                    self.assertIsNone(db_tokens.simkl_pause_until("u1"))
                    self.assertEqual(db.users.find_one()["simkl_rate_limited_id"], "old")

    def test_expired_full_pause_preserves_retry_delay(self):
        for reason in ("metadata_pending", "history_incomplete"):
            with self.subTest(reason=reason):
                col = mongomock.MongoClient().db.grants
                now = datetime.now(UTC)
                grant = dict(_id="u1", watched_request="r", watched_full="f",
                             watched_full_after=now - timedelta(minutes=1))
                col.insert_one(grant)
                saved = self._finish(col, grant, "full", PushResult(partial=True, retry=True, reasons={reason}))
                self.assertGreater(self._ts(saved["watched_due_at"]), now.timestamp() + 299)

    def test_events_run_ending_after_the_wait_still_wakes_the_resync(self):
        col = mongomock.MongoClient().db.grants
        now = datetime.now(UTC)
        grant = {"_id": "u1", "watched_request": "r", "watched_full": "f",
                 "watched_full_after": now - timedelta(seconds=1),
                 "watched_poll_at": now + timedelta(hours=12),
                 "watched_events": {"55": {"token": "t", "progress": 3, "contiguous": True}}}
        col.insert_one(dict(grant))
        saved = self._finish(col, grant, "events", PushResult())
        self.assertLessEqual(self._ts(saved["watched_due_at"]), now.timestamp())
        self.assertEqual(watched_push._pick_mode(saved, now), "full")

    def test_old_response_cannot_replace_new_account_limits(self):
        users = mongomock.MongoClient().db.users
        users.insert_one({"uid": "switched", "simkl_id": "new"})
        with patch.object(db_tokens, "users_collection", users):
            db_tokens.set_simkl_rate_limited("switched", "new", 600)
            db_tokens.record_simkl_budget("switched", 10, simkl_id="new")
            db_tokens.set_simkl_rate_limited("switched", "old", 3600)
            db_tokens.record_simkl_budget("switched", 200, simkl_id="old")
            self.assertIsNotNone(db_tokens.simkl_pause_until("switched"))
            self.assertTrue(db_tokens.is_simkl_budget_low("switched"))
            db_tokens.record_simkl_budget("switched", 75, simkl_id="old")
            self.assertTrue(db_tokens.is_simkl_budget_low("switched"))

    async def test_uncached_429_translates_after_recording_pause(self):
        users = mongomock.MongoClient().db.users
        users.insert_one({"uid": "u1", "simkl_id": "old"})
        response = _mock_response(429, headers={"Retry-After": "3600"})
        with (
            patch.object(db_tokens, "users_collection", users),
            patch("app.services.db.get_or_refresh_simkl_token", AsyncMock(return_value="tok")),
            patch.object(simkl_api, "get_user_anime_list", AsyncMock(side_effect=httpx.HTTPStatusError(
                "limited", request=response.request, response=response))),
        ):
            with self.assertRaises(simkl_library.SimklLibraryRateLimitError):
                await simkl_library._uncached("u1", "tok")
            self.assertAlmostEqual(db_tokens.simkl_pause_until("u1"), time.time()+3600, delta=5)
