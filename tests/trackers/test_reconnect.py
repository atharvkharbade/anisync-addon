import tests  # noqa: F401  isort: skip

import unittest
from datetime import UTC, datetime
from unittest.mock import AsyncMock, patch

import httpx
import mongomock

from app.api import anilist as anilist_api
from app.api import mal as mal_api
from app.api import simkl as simkl_api
from app.routes.auth import helpers
from app.routes.catalog.watchlist import common
from app.services import db as db_package
from app.services import kitsu_user_auth, simkl_auth
from app.services.db import tokens, users
from app.services.recommendations import history

TOKENS = {"mal": "mal_access_token", "anilist": "anilist_token", "simkl": "simkl_access_token"}


class Base(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = mongomock.MongoClient().test
        self.users = self.db.users
        self.users.insert_one({
            "_id": 1, "uid": "u1", "mal_access_token": "t", "anilist_token": "t", "simkl_access_token": "t",
            "anilist_id": "5",
        })
        self.clock = 10_000.0
        self.patch(patch.object(users, "users_collection", self.users))
        self.patch(patch.object(tokens, "users_collection", self.users))
        self.patch(patch.object(db_package, "users_collection", self.users))
        self.patch(patch.object(db_package, "db", self.db))
        self.patch(patch.object(tokens, "invalidate_user_watchlist_cache"))
        self.patch(patch("time.time", lambda: self.clock))

    def patch(self, mocked):
        self.addCleanup(mocked.stop)
        return mocked.start()

    def user(self):
        return self.users.find_one({"uid": "u1"})

    @staticmethod
    def strike(provider, **kwargs):
        getattr(tokens, f"handle_invalid_{provider}_token")("u1", **kwargs)


class TestStrikeRule(Base):
    def test_burst_counts_once_and_three_spaced_rejections_expire(self):
        for provider in TOKENS:
            with self.subTest(provider):
                for _ in range(5):
                    self.strike(provider, expected_token="t")
                self.assertEqual(self.user()[f"{provider}_consecutive_auth_errors"], 1)
                self.clock += 61
                self.strike(provider)
                self.assertNotIn(f"{provider}_token_expired", self.user())
                self.clock += 61
                self.strike(provider)
                user = self.user()
                self.assertTrue(user[f"{provider}_token_expired"])
                self.assertFalse(user[f"{provider}_enabled"])
                self.assertNotIn(f"{provider}_last_auth_error_at", user)

    def test_parallel_workers_reading_the_same_state_count_once(self):
        for provider in TOKENS:
            with self.subTest(provider):
                stale = self.user()
                with patch.object(tokens, "get_user", lambda _: dict(stale)):
                    self.strike(provider)
                    self.clock += 1
                    self.strike(provider)
                self.assertEqual(self.user()[f"{provider}_consecutive_auth_errors"], 1)
                # The second write was refused, not just equal.
                self.assertEqual(self.user()[f"{provider}_last_auth_error_at"], self.clock - 1)

    def test_late_answers_about_an_old_login_are_ignored(self):
        for provider, field in TOKENS.items():
            with self.subTest(provider):
                self.strike(provider, expected_token="old")
                self.assertNotIn(f"{provider}_consecutive_auth_errors", self.user())
                self.strike(provider, expected_token="t")
                reset = getattr(tokens, f"reset_{provider}_error_counter")
                reset("u1", expected_token="old")
                self.assertEqual(self.user()[f"{provider}_consecutive_auth_errors"], 1)
                reset("u1", expected_token="t")
                self.assertEqual(self.user()[f"{provider}_consecutive_auth_errors"], 0)

    def test_mal_rejection_still_forces_a_refresh(self):
        self.strike("mal", expected_token="t")
        self.assertLess(self.user()["mal_expires_at"], datetime.now(UTC).replace(tzinfo=None))

    def test_kitsu_burst_counts_once_and_third_spaced_one_expires(self):
        grants = self.db.kitsu_user_grants
        grant = {"_id": "u1", "link_id": "l", "revision": "r"}
        grants.insert_one(dict(grant))
        with (
            patch.object(kitsu_user_auth, "grants", return_value=grants),
            patch.object(kitsu_user_auth, "invalidate_kitsu_cache") as invalidate,
        ):
            for _ in range(5):
                kitsu_user_auth._strike(grant)
            self.assertEqual(grants.find_one()["consecutive_auth_errors"], 1)
            for _ in range(2):
                self.assertNotIn("token_expired", grants.find_one())
                self.clock += 61
                kitsu_user_auth._strike(grant)
            self.assertTrue(grants.find_one()["token_expired"])
            invalidate.assert_called_once()


class TestReconnect(Base):
    def test_new_or_removed_login_starts_from_zero(self):
        for provider, field in TOKENS.items():
            for connect in (True, False):
                with self.subTest(provider=provider, connect=connect):
                    self.users.update_one({"uid": "u1"}, {"$set": {field: "t"}})
                    original = self.user()
                    updated = dict(original)
                    if connect:
                        helpers.apply_verified_tracker(updated, provider, {field: "new"})
                    else:
                        updated.pop(field)
                    # Counted after the page read the user.
                    self.users.update_one({"uid": "u1"}, {"$set": {
                        f"{provider}_consecutive_auth_errors": 2, f"{provider}_last_auth_error_at": self.clock,
                    }})
                    self.assertTrue(helpers.save_tracker_connection(provider, original, updated))
                    self.assertNotIn(f"{provider}_consecutive_auth_errors", self.user())
                    self.assertNotIn(f"{provider}_last_auth_error_at", self.user())

    def test_last_strike_during_a_reconnect_does_not_expire_the_new_login(self):
        for provider, field in TOKENS.items():
            with self.subTest(provider):
                self.users.update_one({"uid": "u1"}, {"$set": {f"{provider}_consecutive_auth_errors": 2}})
                original = self.user()
                updated = dict(original)
                helpers.apply_verified_tracker(updated, provider, {field: "new"})
                self.clock += 61
                self.strike(provider, expected_token="t")
                self.assertTrue(self.user()[f"{provider}_token_expired"])
                saved = helpers.save_tracker_connection(provider, original, updated)
                if provider == "mal":  # the strike also changed the expiry time, so the sign-in is refused and retried
                    self.assertFalse(saved)
                    self.assertEqual(self.user()[field], "t")
                    continue
                self.assertTrue(saved)
                user = self.user()
                self.assertEqual((user[field], user[f"{provider}_enabled"]), ("new", True))
                self.assertNotIn(f"{provider}_token_expired", user)
                self.assertNotIn(f"{provider}_expired_at", user)

    def test_switching_a_tracker_off_during_a_reconnect_is_kept(self):
        original = self.user()
        updated = dict(original)
        helpers.apply_verified_tracker(updated, "anilist", {"anilist_token": "new"})
        self.users.update_one({"uid": "u1"}, {"$set": {"anilist_enabled": False}})
        original["anilist_enabled"] = True  # read before the user switched it off
        self.assertTrue(helpers.save_tracker_connection("anilist", original, {**updated, "anilist_enabled": True}))
        self.assertEqual((self.user()["anilist_token"], self.user()["anilist_enabled"]), ("new", False))

    def test_reconnect_keeps_a_tracker_the_user_switched_off(self):
        self.users.update_one({"uid": "u1"}, {"$set": {"mal_enabled": False}})
        original = self.user()
        updated = dict(original)
        helpers.apply_verified_tracker(updated, "mal", {"mal_access_token": "new"})
        helpers.save_tracker_connection("mal", original, updated)
        self.assertFalse(self.user()["mal_enabled"])


class TestCallers(Base):
    async def test_mal_refresh_failures(self):
        def answer(status, error):
            return httpx.Response(status, json={"error": error}, request=httpx.Request("POST", "https://myanimelist.net"))

        for status, error, expired in ((401, "invalid_client", False), (400, "invalid_client", False),
                                       (400, "invalid_grant", True), (401, "invalid_request", True), (403, "", False)):
            with self.subTest(status=status, error=error):
                self.users.update_one({"uid": "u1"}, {"$set": {
                    "mal_refresh_token": "r", "mal_expires_at": datetime(2020, 1, 1)}, "$unset": {"mal_token_expired": ""}})
                with patch.object(mal_api, "get_client") as client:
                    client.return_value.request = AsyncMock(return_value=answer(status, error))
                    client.return_value.post = AsyncMock(return_value=answer(status, error))
                    self.assertIsNone(await tokens.get_or_refresh_mal_token("u1"))
                self.assertEqual(bool(self.user().get("mal_token_expired")), expired)

    async def test_profile_sync_respects_the_cooldown_and_clears(self):
        from app.routes.ui import profile_sync

        viewer = {"id": 5, "name": "n", "avatar": {}}
        self.users.update_one({"uid": "u1"}, {"$unset": {"mal_access_token": "", "simkl_access_token": ""}, "$set": {
            "anilist_consecutive_auth_errors": 1, "anilist_last_auth_error_at": self.clock - 60}})
        with (
            patch.object(anilist_api, "get_viewer", AsyncMock(return_value=viewer)) as api,
            patch.object(profile_sync, "_refresh_playback_profile_names", AsyncMock(return_value=False)),
        ):
            await profile_sync.sync_user_profiles_task("u1")
            api.assert_not_awaited()
            self.clock += 7200
            await profile_sync.sync_user_profiles_task("u1")
            api.assert_awaited_once()
        self.assertEqual(self.user()["anilist_consecutive_auth_errors"], 0)

    async def test_anilist_catalog_success_clears_and_cache_hit_does_not(self):
        calls = (
            ("get_user_anime_list", {"lists": []}, lambda: common.get_cached_anilist_user_anime_list("u1", "t", 5, "CURRENT")),
            ("get_user_favourites", [], lambda: common.get_cached_anilist_favourites("u1", "t", 5)),
            ("get_user_custom_anime_lists", [], lambda: common.get_cached_anilist_custom_lists("u1", "t", 5)),
        )
        for name, answer, call in calls:
            with (
                self.subTest(name),
                patch.object(anilist_api, "get_outdated_duplicate_entries", AsyncMock(return_value=[])),
                patch.object(anilist_api, name, AsyncMock(return_value=answer)) as api,
            ):
                self.users.update_one({"uid": "u1"}, {"$set": {"anilist_consecutive_auth_errors": 2}})
                await call()
                self.assertEqual(self.user()["anilist_consecutive_auth_errors"], 0)
                self.users.update_one({"uid": "u1"}, {"$set": {"anilist_consecutive_auth_errors": 2}})
                await call()
                api.assert_awaited_once()
                self.assertEqual(self.user()["anilist_consecutive_auth_errors"], 2)

    async def test_history_skips_anilist_during_the_cooldown(self):
        user = {"uid": "u1", "anilist_token": "t", "anilist_id": "5", "anilist_last_auth_error_at": self.clock - 60}
        with patch.object(anilist_api, "get_user_anime_list", AsyncMock(return_value={"lists": []})) as api:
            _, merged = await history._fetch_tracker_rows(user, "u1")
            api.assert_not_awaited()
            self.assertFalse(merged.complete)
            await history._fetch_tracker_rows({**user, "anilist_last_auth_error_at": self.clock - 7201}, "u1")
            api.assert_awaited_once()

    async def _simkl_rejection(self, **fields):
        self.users.update_one({"uid": "u1"}, {"$set": {"simkl_access_token": "simkl_at_x", **fields}})
        with (
            patch.object(db_package, "get_or_refresh_simkl_token", AsyncMock(side_effect=["simkl_at_x", None])),
            self.assertRaises(simkl_api.SimklTokenInvalidError),
        ):
            await simkl_auth.call_with_simkl_token(
                "u1", AsyncMock(side_effect=simkl_api.SimklTokenInvalidError("rejected"))
            )
        return self.user().get("simkl_consecutive_auth_errors", 0)

    async def test_simkl_v2_without_refresh_token_counts(self):
        self.assertEqual(await self._simkl_rejection(), 1)

    async def test_simkl_v2_failed_refresh_does_not_count(self):
        self.assertEqual(await self._simkl_rejection(simkl_refresh_token="simkl_rt_x"), 0)

    async def test_automatic_mal_refresh_keeps_the_count(self):
        self.users.update_one({"uid": "u1"}, {"$set": {
            "mal_refresh_token": "r", "mal_expires_at": datetime(2020, 1, 1),
            "mal_consecutive_auth_errors": 2, "mal_last_auth_error_at": self.clock,
        }})
        answer = {"access_token": "n", "refresh_token": "r2", "expires_in": 3600}
        with patch.object(mal_api, "refresh_token", AsyncMock(return_value=answer)):
            self.assertEqual(await tokens.get_or_refresh_mal_token("u1"), "n")
        self.assertEqual(self.user()["mal_consecutive_auth_errors"], 2)

    def test_only_a_401_is_a_dead_mal_login(self):
        def answer(status):
            return httpx.Response(status, request=httpx.Request("GET", "https://api.myanimelist.net"))

        for status, sign_in, dead in ((401, False, True), (400, False, False), (403, False, False),
                                      (400, True, True), (401, True, True), (403, True, False)):
            with self.subTest(status=status, sign_in=sign_in):
                with self.assertRaises(mal_api.MalTokenInvalidError if dead else httpx.HTTPStatusError):
                    mal_api._raise_for_status(answer(status), sign_in=sign_in)
