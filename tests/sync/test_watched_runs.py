import tests  # noqa: F401  isort: skip

import unittest
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, Mock, patch

from quart import render_template

from app.factory import create_app
from app.routes.auth import watched_sync as routes
from app.services import watched_push
from app.services.db.playback_grants import LinkConflict
from app.services.progress_sync import ResolvedIds, record_sync_results
from app.services.sync_result import TrackerResult
from app.services.watched_titles import PushResult, WatchedTitle
from config import Config

GRANT = {
    "_id": "viewer", "link_id": "link", "watched_consent": "consent",
    "watched_sync_enabled": True, "watched_request": "request", "watched_full": "import", "watched_started": True,
}


class TestWatchedScheduling(unittest.IsolatedAsyncioTestCase):
    async def test_lease_denial_and_throttle_skip_the_handler(self):
        with (
            patch.object(watched_push, "claim_write_lease", return_value=None) as claim,
            patch.object(watched_push, "_run_claimed", AsyncMock()) as work,
        ):
            await watched_push.run("viewer", "stremio")
        claim.assert_called_once_with("watched-push:stremio:viewer", duration=180)
        work.assert_not_awaited()

        with patch.object(watched_push, "grants") as grants, patch.object(watched_push, "_sync", AsyncMock()) as sync:
            grants.return_value.find_one.return_value = {**GRANT, "watched_attempted_at": datetime.now(UTC)}
            await watched_push._run_claimed("viewer", "stremio", "lease", "owner")
        sync.assert_not_awaited()
        self.assertGreater(
            grants.return_value.update_one.call_args.args[1]["$set"]["watched_due_at"], datetime.now(UTC),
        )

    async def test_partial_cap_keeps_import_and_newer_request_is_preserved(self):
        engine = Mock()
        with (
            patch.object(watched_push, "grants", return_value=engine),
            patch.object(watched_push, "account_lock", return_value=nullcontext()),
        ):
            engine.find_one.return_value = GRANT
            watched_push._finish("stremio", GRANT, "full", PushResult(written=500, retry=True), "partial")
            update = engine.update_one.call_args.args[1]
            self.assertIn("watched_due_at", update["$set"])
            self.assertNotIn("watched_full", update.get("$unset", {}))

            engine.find_one.return_value = {**GRANT, "watched_request": "new", "watched_full": "new-import"}
            watched_push._finish("stremio", GRANT, "full", PushResult(), "ok")
            update = engine.update_one.call_args.args[1]
            self.assertNotIn("watched_full", update.get("$unset", {}))
            self.assertNotIn("watched_due_at", update.get("$unset", {}))

    async def test_disable_and_reenable_keep_full_checkpoint_and_change_consent(self):
        with patch.object(watched_push, "grants") as grants:
            collection = grants.return_value
            collection.update_one.return_value.matched_count = 1
            self.assertFalse(watched_push.set_preference("stremio", GRANT, False))
            disabled = collection.update_one.call_args.args[1]
            self.assertNotEqual(disabled["$set"]["watched_consent"], "consent")
            self.assertNotIn("watched_full", disabled["$unset"])
            self.assertTrue(watched_push.set_preference("stremio", {**GRANT, "watched_sync_enabled": False}, True))
            self.assertNotIn("watched_full", collection.update_one.call_args.args[1]["$set"])
            self.assertTrue(watched_push.set_preference("stremio", {"_id": "viewer", "link_id": "new"}, True))
            self.assertIn("watched_full", collection.update_one.call_args.args[1]["$set"])

    async def test_disabled_and_changed_grants_block_writes(self):
        with (
            patch.object(watched_push, "renew_write_lease", return_value=True) as renew,
            patch.object(watched_push, "grants") as grants,
        ):
            grants.return_value.find_one.return_value = None
            with self.assertRaises(watched_push.LinkConflict):
                watched_push._check_write("stremio", GRANT, "lease", "owner")
        renew.assert_called_once_with("lease", "owner", 180)
        scope = grants.return_value.find_one.call_args.args[0]
        self.assertTrue(scope["watched_sync_enabled"])
        self.assertEqual((scope["link_id"], scope["watched_consent"], scope["watched_full"]), ("link", "consent", "import"))

    async def test_event_uses_title_only_and_defers_sparse_ranges(self):
        event = {"kitsu_id": "7", "contiguous": False, "progress": 5}
        grant = {**GRANT, "watched_events": {"7": event}}
        with (
            patch.object(watched_push, "exact_user", return_value={"uid": "viewer", "enable_recommendations": False}),
            patch.object(watched_push, "fetch_tracker_shows", AsyncMock()) as history,
            patch.object(watched_push, "read_state", return_value={"7": 1}),
            patch.object(watched_push, "project_watched_titles", return_value=([], 0)) as project,
            patch.dict(watched_push._ENGINES, stremio=AsyncMock()),
        ):
            await watched_push._sync("stremio", grant, "events", PushResult(), Mock())
        project.assert_called_once_with({"uid": "viewer", "enable_recommendations": False}, [])
        history.assert_not_awaited()

    async def test_defers_hidden_series_events_without_clearing_them(self):
        grant = {**GRANT, "watched_events": {"7": {"token": "series"}, "8": {"token": "movie"}}}
        collection = Mock()
        collection.find_one.return_value = grant
        with (
            patch.object(watched_push, "grants", return_value=collection),
            patch.object(watched_push, "account_lock", return_value=nullcontext()),
        ):
            result = PushResult(written=1, partial=True, skipped_hidden_episodes={"7"})
            watched_push._finish("stremio", grant, "events", result, "partial")
        update = collection.update_one.call_args.args[1]
        self.assertNotIn("watched_events.7", update["$unset"])
        self.assertIn("watched_events.8", update["$unset"])
        self.assertEqual(update["$set"]["watched_sync_counts"]["skipped_hidden_episodes"], 1)
        self.assertGreater(update["$set"]["watched_due_at"], datetime.now(UTC) + timedelta(hours=11))

    async def test_only_stremio_receives_hiding_options(self):
        title = WatchedTitle("7", "series", 3, 6, "Series")
        user = {"uid": "viewer", "skip_mixed_episodes": True}
        stremio_engine, nuvio_engine = AsyncMock(), AsyncMock()
        with (
            patch.object(watched_push, "exact_user", return_value=user),
            patch.object(watched_push, "read_state", return_value={}),
            patch.object(watched_push, "project_watched_titles", return_value=([title], 0)),
            patch.object(watched_push, "warm_metadata", new_callable=AsyncMock, return_value=False),
            patch.dict(watched_push._ENGINES, stremio=stremio_engine, nuvio=nuvio_engine),
        ):
            for provider in ("stremio", "nuvio"):
                await watched_push._sync(provider, GRANT, "events", PushResult(), Mock())
        self.assertTrue(stremio_engine.await_args.kwargs["options"].mixed)
        self.assertNotIn("options", nuvio_engine.await_args.kwargs)
        self.assertEqual(nuvio_engine.await_args.args[1], [(title, 0)])

    async def test_stremio_aborts_a_series_write_if_hiding_turns_on_during_sync(self):
        title = WatchedTitle("7", "series", 3, 6, "Series")

        async def engine(*args, before_write, **kwargs):
            before_write()

        with (
            patch.object(watched_push, "exact_user", side_effect=[
                {"uid": "viewer"}, {"uid": "viewer", "skip_recap_episodes": True},
            ]),
            patch.object(watched_push, "read_state", return_value={}),
            patch.object(watched_push, "project_watched_titles", return_value=([title], 0)),
            patch.object(watched_push, "warm_metadata", new_callable=AsyncMock, return_value=False),
            patch.dict(watched_push._ENGINES, stremio=engine),
        ):
            with self.assertRaises(watched_push.LinkConflict):
                await watched_push._sync("stremio", GRANT, "events", PushResult(), Mock())

    async def test_endpoint_origin_account_proof_and_resync_limit(self):
        app = create_app()
        headers = {"Origin": "https://anisync.test", "Host": "anisync.test"}
        collection = Mock()
        collection.find_one.return_value = {
            **GRANT, "login_enabled": True, "watched_resync_at": datetime.now(UTC) - timedelta(minutes=1),
        }
        with (
            patch.object(Config, "PROTOCOL", "https"),
            patch.object(Config, "REDIRECT_URL", "anisync.test"),
            patch.object(routes, "target_uid", return_value="viewer"),
            patch.object(routes, "session", {"playback_auth": {"provider": "manifest"}}),
            patch.object(routes, "exact_user", return_value={"uid": "viewer"}),
            patch.object(routes, "grants", return_value=collection),
            patch.object(routes, "account_lock", return_value=nullcontext()),
            patch.object(routes, "owns_account", side_effect=[False, True]),
            patch.object(watched_push, "start_requested") as started,
        ):
            data = {"provider": "stremio"}
            async with app.test_request_context(
                "/watched-sync/resync", method="POST", headers={**headers, "Origin": "https://bad.test"}, json=data,
            ):
                wrong_origin = await routes.watched_sync_resync()
            async with app.test_request_context("/watched-sync/resync", method="POST", headers=headers, json=data):
                forbidden = await routes.watched_sync_resync()
            async with app.test_request_context("/watched-sync/resync", method="POST", headers=headers, json=data):
                limited = await routes.watched_sync_resync()
        self.assertEqual([wrong_origin[1], forbidden[1], limited[1]], [403, 403, 429])
        started.assert_not_called()
        self.assertIn("10 minutes", limited[0]["error"])

    async def test_new_connected_profile_shows_unchecked_opt_in(self):
        app = create_app()
        async with app.test_request_context("/configure"):
            html = await render_template(
                "playback_accounts.html",
                playback_grants={"stremio": {"profile_name": "New profile", "login_enabled": True}},
                playback_owner=True,
            )
        control = html.split('id="stremio-watched"', 1)[1].split(">", 1)[0]
        self.assertNotIn("checked", control)
        self.assertIn("Mark episodes watched when my trackers update", html)

    async def test_confirmed_tracker_success_triggers_and_isolates_schedule_failure(self):
        ids = ResolvedIds("7", "17", None, None)
        with (
            patch("app.services.db.update_user_fields"),
            patch.object(watched_push, "request_episode_sync", side_effect=RuntimeError) as schedule,
        ):
            user = {"uid": "viewer"}
            for status in ("skipped", "ok"):
                record_sync_results(
                    user, ids, 4, {"mal": TrackerResult(status)}, source="subtitles", watched_kind="series",
                )
        schedule.assert_called_once_with("viewer", ids, 4, kind="series", title=None, contiguous=True)


class TestWatchedLockClash(unittest.IsolatedAsyncioTestCase):
    async def test_account_lock_clash_is_info_not_warning(self):
        with patch.object(watched_push, "available", return_value=True), \
                patch.object(watched_push, "claim_write_lease", return_value="owner"), \
                patch.object(watched_push, "release_write_lease"), \
                patch.object(watched_push, "_run_claimed", AsyncMock(side_effect=LinkConflict())):
            with self.assertLogs("anisync.sync", level="INFO") as logs:
                await watched_push.run("2000002", "nuvio")
        self.assertTrue(any("busy with another update" in line for line in logs.output))
        self.assertFalse(any("WARNING" in line for line in logs.output))

    async def test_other_errors_still_warn(self):
        with patch.object(watched_push, "available", return_value=True), \
                patch.object(watched_push, "claim_write_lease", return_value="owner"), \
                patch.object(watched_push, "release_write_lease"), \
                patch.object(watched_push, "_run_claimed", AsyncMock(side_effect=RuntimeError())):
            with self.assertLogs("anisync.sync", level="WARNING") as logs:
                await watched_push.run("2000002", "nuvio")
        self.assertTrue(any("Watched sync worker failed: RuntimeError" in line for line in logs.output))
