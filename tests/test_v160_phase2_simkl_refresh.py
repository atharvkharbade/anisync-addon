import tests  # noqa: F401  isort: skip

import asyncio
import unittest
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from pymongo.errors import PyMongoError

from tests.phase6a_test_support import isolated_configure_save

from app.api import simkl
from app.routes.ui import config_form
from app.services import db, simkl_auth
from app.services.db import tokens

ACCESS = "simkl_at_old"
REFRESH = "simkl_rt_stable"
NEW_ACCESS = "simkl_at_new"


class TokenCollection:
    def __init__(self):
        self.doc = {
            "uid": "uid",
            "simkl_access_token": ACCESS,
            "simkl_refresh_token": REFRESH,
            "simkl_expires_at": datetime.now(UTC).replace(tzinfo=None) + timedelta(hours=2),
        }

    def get_user(self, _):
        return dict(self.doc)

    def find_one(self, query, projection=None):
        if "simkl_refresh_lock_until" in query and "simkl_refresh_lock_until" not in self.doc:
            return None
        return dict(self.doc)

    def update_one(self, query, update):
        if "$or" in query and self.doc.get("simkl_refresh_lock_owner"):
            return SimpleNamespace(matched_count=0)
        for key in ("simkl_access_token", "simkl_refresh_lock_owner"):
            if key in query and self.doc.get(key) != query[key]:
                return SimpleNamespace(matched_count=0)
        self.doc.update(update.get("$set", {}))
        for key in update.get("$unset", {}):
            self.doc.pop(key, None)
        return SimpleNamespace(matched_count=1)


class TestRefresh(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.collection = TokenCollection()
        patches = (
            patch.object(tokens, "get_user", self.collection.get_user),
            patch.object(tokens, "users_collection", self.collection),
            patch.object(tokens, "_simkl_refresh_locks", defaultdict(asyncio.Lock)),
            patch.object(tokens, "invalidate_user_watchlist_cache"),
        )
        for mocked in patches:
            mocked.start()
            self.addCleanup(mocked.stop)

    async def test_workers_share_one_lease_and_configure_keeps_refreshed_grant(self):
        stale_form = self.collection.get_user("uid")
        refreshing = asyncio.Event()
        release = asyncio.Event()

        async def refresh(token):
            self.assertEqual(token, REFRESH)
            self.assertIn("simkl_refresh_lock_owner", self.collection.doc)
            refreshing.set()
            await release.wait()
            return {"access_token": NEW_ACCESS, "expires_in": 604800}

        with patch.object(simkl, "refresh_access_token", AsyncMock(side_effect=refresh)) as remote:
            worker_one = asyncio.create_task(tokens.get_or_refresh_simkl_token("alias"))
            await refreshing.wait()
            with (
                patch.object(tokens, "_simkl_refresh_locks", defaultdict(asyncio.Lock)),
                patch.object(tokens, "_wait_for_other_refresh", wraps=tokens._wait_for_other_refresh) as wait,
            ):
                worker_two = asyncio.create_task(tokens.get_or_refresh_simkl_token("uid"))
                await asyncio.sleep(0)
                wait.assert_awaited_once()
                release.set()
                self.assertEqual(await asyncio.gather(worker_one, worker_two), [NEW_ACCESS, NEW_ACCESS])

        remote.assert_awaited_once_with(REFRESH)
        self.assertEqual(self.collection.doc["simkl_refresh_token"], REFRESH)
        self.assertNotIn("simkl_refresh_lock_owner", self.collection.doc)
        self.assertGreater(self.collection.doc["simkl_refresh_expires_at"], datetime.now(UTC).replace(tzinfo=None))
        with isolated_configure_save(self.collection.doc) as save:
            await config_form.handle_configure_form(stale_form, {})
        self.assertEqual(stale_form["simkl_access_token"], NEW_ACCESS)
        self.assertIn("simkl_refresh_expires_at", stale_form)
        self.assertNotIn("simkl_access_token", save.writes[0][1]["$set"])

    async def test_reconnect_during_refresh_fences_success_and_failure(self):
        for rejected in (False, True):
            with self.subTest(rejected=rejected):
                self.collection = TokenCollection()
                with (
                    patch.object(tokens, "get_user", self.collection.get_user),
                    patch.object(tokens, "users_collection", self.collection),
                ):

                    async def refresh(_, rejected=rejected):
                        self.collection.doc.update(
                            simkl_access_token="simkl_at_reconnected",
                            simkl_refresh_token="simkl_rt_reconnected",
                        )
                        self.collection.doc.pop("simkl_refresh_lock_owner")
                        if rejected:
                            raise simkl.SimklOAuthError("invalid_grant")
                        return {"access_token": NEW_ACCESS, "expires_in": 604800}

                    with patch.object(simkl, "refresh_access_token", AsyncMock(side_effect=refresh)):
                        self.assertEqual(await tokens.get_or_refresh_simkl_token("uid"), "simkl_at_reconnected")
                self.assertNotIn("simkl_token_expired", self.collection.doc)
                self.assertEqual(self.collection.doc["simkl_refresh_token"], "simkl_rt_reconnected")

    async def test_invalid_grant_marks_expired_and_transient_errors_do_not(self):
        for error in (TimeoutError(), simkl.SimklOAuthError("invalid_client")):
            with patch.object(simkl, "refresh_access_token", AsyncMock(side_effect=error)):
                self.assertEqual(await tokens.get_or_refresh_simkl_token("uid"), ACCESS)
                self.assertIsNone(await tokens.get_or_refresh_simkl_token("uid", force=True, rejected_token=ACCESS))
                self.assertNotIn("simkl_token_expired", self.collection.doc)
        with patch.object(simkl, "refresh_access_token", AsyncMock(side_effect=simkl.SimklOAuthError("invalid_grant"))):
            self.assertIsNone(await tokens.get_or_refresh_simkl_token("uid"))
        self.assertTrue(self.collection.doc["simkl_token_expired"])
        self.assertFalse(self.collection.doc["simkl_enabled"])

    async def test_oauth_refresh_keeps_strikes_until_a_resource_call_succeeds(self):
        self.collection.doc["simkl_consecutive_auth_errors"] = 2
        with patch.object(
            simkl,
            "refresh_access_token",
            AsyncMock(return_value={"access_token": NEW_ACCESS, "expires_in": 604800}),
        ):
            self.assertEqual(await tokens.get_or_refresh_simkl_token("uid"), NEW_ACCESS)
        self.assertEqual(self.collection.doc["simkl_consecutive_auth_errors"], 2)

    async def test_lease_failure_never_refreshes(self):
        with (
            patch.object(self.collection, "update_one", side_effect=PyMongoError),
            patch.object(simkl, "refresh_access_token", AsyncMock()) as remote,
        ):
            self.assertEqual(await tokens.get_or_refresh_simkl_token("uid"), ACCESS)
            self.collection.doc["simkl_expires_at"] = datetime.now(UTC).replace(tzinfo=None) - timedelta(seconds=1)
            self.assertIsNone(await tokens.get_or_refresh_simkl_token("uid"))
            remote.assert_not_awaited()

    async def test_forced_retry_reuses_already_changed_token(self):
        self.collection.doc["simkl_access_token"] = NEW_ACCESS
        with patch.object(simkl, "refresh_access_token", AsyncMock()) as remote:
            self.assertEqual(
                await tokens.get_or_refresh_simkl_token("uid", force=True, rejected_token=ACCESS), NEW_ACCESS
            )
            remote.assert_not_awaited()

    async def test_v1_is_returned_without_lease_even_when_forced(self):
        self.collection.doc["simkl_access_token"] = "v1"
        with patch.object(tokens, "_acquire_refresh_lease") as acquire:
            self.assertEqual(await tokens.get_or_refresh_simkl_token("uid", force=True), "v1")
            acquire.assert_not_called()


class TestCallWithToken(unittest.IsolatedAsyncioTestCase):
    async def test_invalid_token_retries_once_and_counts_final_failure_once(self):
        fn = AsyncMock(side_effect=simkl.SimklTokenInvalidError("rejected"))
        with (
            patch.object(db, "get_or_refresh_simkl_token", AsyncMock(side_effect=[ACCESS, NEW_ACCESS])) as get,
            patch.object(db, "handle_invalid_simkl_token") as strike,
        ):
            with self.assertRaises(simkl.SimklTokenInvalidError):
                await simkl_auth.call_with_simkl_token("uid", fn)
        get.assert_awaited_with("uid", force=True, rejected_token=ACCESS)
        self.assertEqual([call.args[0] for call in fn.await_args_list], [ACCESS, NEW_ACCESS])
        strike.assert_called_once_with("uid", expected_token=NEW_ACCESS)

    async def test_scope_sets_reconnect_without_refresh_and_transient_retries_no_bearer(self):
        with (
            patch.object(db, "get_or_refresh_simkl_token", AsyncMock(return_value=ACCESS)) as get,
            patch.object(tokens, "mark_simkl_reconnect") as mark,
            patch.object(db, "get_user", return_value={"uid": "uid", "simkl_refresh_token": REFRESH}),
            patch.object(db, "handle_invalid_simkl_token") as strike,
        ):
            with self.assertRaises(simkl.SimklScopeError):
                await simkl_auth.call_with_simkl_token(
                    "uid", AsyncMock(side_effect=simkl.SimklScopeError("insufficient_scope"))
                )
            get.assert_awaited_once_with("uid")
            mark.assert_called_once_with("uid", ACCESS, "insufficient_scope")
            strike.assert_not_called()

            fn = AsyncMock(side_effect=simkl.SimklTokenInvalidError("rejected"))
            get.side_effect = [ACCESS, None]
            with self.assertRaises(simkl.SimklTokenInvalidError):
                await simkl_auth.call_with_simkl_token("uid", fn)
            fn.assert_awaited_once_with(ACCESS)
            strike.assert_not_called()

    async def test_successful_retry_and_legacy_non_counting_caller(self):
        with (
            patch.object(db, "get_or_refresh_simkl_token", AsyncMock(side_effect=[ACCESS, NEW_ACCESS])) as get,
            patch.object(db, "reset_simkl_error_counter") as reset,
            patch.object(db, "handle_invalid_simkl_token") as strike,
        ):
            fn = AsyncMock(side_effect=[simkl.SimklTokenInvalidError("rejected"), "ok"])
            self.assertEqual(await simkl_auth.call_with_simkl_token("uid", fn), "ok")
            reset.assert_called_once_with("uid", expected_token=NEW_ACCESS)
            get.reset_mock()
            with self.assertRaises(simkl.SimklTokenInvalidError):
                await simkl_auth.call_with_simkl_token(
                    "uid",
                    AsyncMock(side_effect=simkl.SimklTokenInvalidError("rejected")),
                    count_strikes=False,
                    token_hint="v1",
                )
            get.assert_not_awaited()
            strike.assert_not_called()
