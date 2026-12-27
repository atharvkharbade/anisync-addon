import tests  # noqa: F401  isort: skip

import asyncio
import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from urllib.parse import quote

import mongomock
from quart import Quart

from app.factory import create_app
from app.lib.log import redact
from app.routes import events as event_routes
from app.routes.events import parse_event_path
from app.routes.install_access import InstallAccess
from app.routes.manifest.builder import build_base_manifest, build_user_manifest
from app.routes.ui.config_form import handle_configure_form
from app.services import playback_events
from app.services.db import events as store
from app.services.db import users as db_users
from app.services.progress_sync import ParsedId, parse_stremio_id, tracking_threshold
from config import Config
from tests.support.config_page import isolated_configure_save
from tests.sync.test_player_jobs import _PARSED, MemoryCollection

_STOP = b"/install_token/player/anime/kitsu%3A123%3A2%3A7%2Fhash%2Ffile/action=stop&currentTime=89&duration=100.json"


class EventProtocolTests(unittest.TestCase):
    def test_player_handles_encoded_id_and_ignores_unknown_escapes(self):
        event = parse_event_path(_STOP.replace(b".json", b"&ignored=x%26duration%3D0.json"))
        self.assertEqual(event.parsed, ParsedId("kitsu", "123", 7, 2))
        self.assertEqual((event.action, event.position, event.duration), ("stop", 89, 100))

    def test_library_list_does_not_let_encoded_slash_escape_extra(self):
        for wire_ids in (
            b"kitsu%3A42%3A5%2Fhash%2Ffile%2Ckitsu%3A42%3A6",
            b"kitsu:42:5%2Fhash%2Ffile,kitsu:42:6",
        ):
            event = parse_event_path(b"/install_token/library/series/kitsu%3A42/action=watched&videoId=" + wire_ids + b".json")
            self.assertEqual([v.episode for v in event.videos], [5, 6])

    def test_invalid_inputs_cannot_become_episode_one_or_whole_title(self):
        for video_ids in ("", "kitsu:99:7", "kitsu:42:0", "kitsu:42:oops", ",".join(["kitsu:42:1"] * 101)):
            path = f"/install_token/library/anime/kitsu:42/action=watched&videoId={quote(video_ids)}.json"
            self.assertIsNone(parse_event_path(path.encode()))
        self.assertIsNone(parse_event_path(_STOP.replace(b"89", b"-89")))
        self.assertIsNone(parse_event_path(_STOP.replace(b"89", b"172800001")))
        self.assertIsNone(parse_event_path(_STOP.replace(b"89", b"89&currentTime=0")))
        self.assertIsNone(parse_event_path(_STOP.replace(b"kitsu", b"tt")))
        self.assertIsNone(parse_event_path(_STOP + b"x" * 4096))
        self.assertEqual(parse_stremio_id("kitsu:42:bad").episode, 1)

    def test_library_whole_title_and_parser_fixtures(self):
        event = parse_event_path(b"/install_token/library/movie/mal%3A42/action=watched.json")
        self.assertEqual(event.videos, ())
        for source in ("kitsu", "mal", "anilist", "simkl"):
            for suffix, episode, season in (("", 1, None), (":7", 7, None), (":2:7", 7, 2)):
                self.assertEqual(parse_stremio_id(f"{source}:42{suffix}", strict=True), ParsedId(source, "42", episode, season))

    def test_manifest_adds_events_to_fresh_resources_on_both_branches(self):
        # Show-page link catalogs are always listed, so catalog and meta are always served.
        minimal = {"enable_search": False, "enable_catalogs": False, "tracking_events_enabled": False}
        self.assertEqual(build_base_manifest()["resources"], ["subtitles"])
        self.assertEqual(build_user_manifest("uid", minimal)["resources"], ["subtitles", "catalog", "meta"])
        user = {**minimal, "tracking_events_enabled": True}
        for enable_catalogs in (True, False):
            resources = build_user_manifest("uid", {**user, "enable_catalogs": enable_catalogs})["resources"]
            self.assertEqual([value["name"] for value in resources[-2:]], ["player", "library"])
            self.assertEqual(resources[-1]["idPrefixes"], ["kitsu:", "mal:", "anilist:", "simkl:"])
        self.assertEqual(build_user_manifest("uid", minimal)["resources"], ["subtitles", "catalog", "meta"])

    def test_threshold_validation(self):
        for value, expected in (("42", 50), ("96", 95), ("80.5", 75), (None, 75), ("", 75), ("81", 81)):
            self.assertEqual(tracking_threshold(value), expected)


class EventRouteTests(unittest.IsolatedAsyncioTestCase):
    async def test_ack_after_persist_with_cors_and_without_path_in_logs(self):
        app = create_app()
        client = app.test_client()
        with (
            patch("app.routes.events.resolve_install", return_value=InstallAccess({"uid": "uid", "tracking_events_enabled": True})) as lookup,
            patch("app.routes.events.accept_player", return_value=(["stop-job"], None)) as persist,
            patch("app.routes.events.active_user", return_value={"uid": "uid"}),
            patch("app.routes.events.schedule_event_work") as schedule,
            patch.object(Config, "LOG_ACCESS", "on"),
            self.assertLogs("anisync.http") as logs,
        ):
            response = await client.get(_STOP.decode(), scope_base={"raw_path": _STOP})
            self.assertEqual(await response.get_json(), {"success": True})
            self.assertEqual(response.headers["Cache-Control"], "no-store")
            self.assertEqual(response.headers["Access-Control-Allow-Origin"], "*")
            lookup.assert_called_once_with("install_token")
            self.assertEqual(persist.call_args.args[-3:], ("stop", 89, 100))
            schedule.assert_called_once_with(["stop-job"], None, "stop")
        self.assertIn("/player stop", logs.output[0])
        self.assertNotIn("install_token", logs.output[0])
        self.assertNotIn("duration", logs.output[0])
        self.assertEqual(redact(_STOP.decode()), "/player")

    async def test_malformed_disabled_and_head_are_no_ops(self):
        client = create_app().test_client()
        with (
            patch("app.routes.events.resolve_install", return_value=None) as lookup,
            patch("app.routes.events.schedule_event_work") as schedule,
        ):
            for path in ("/install_token/player", "/install_token/library", _STOP.decode()):
                response = await client.get(path, scope_base={"raw_path": path.encode()})
                self.assertEqual(response.status_code, 200)
                self.assertEqual(await response.get_json(), {"success": True})
            response = await client.head(_STOP.decode(), scope_base={"raw_path": _STOP})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.headers["Cache-Control"], "no-store")
            lookup.assert_called_once()
            # The dispatcher receives no work for an unknown account.
            self.assertEqual(schedule.call_args.args[:2], ([], None))

    async def test_generic_event_error_logs_only_exception_type(self):
        with (
            patch("app.routes.events._allow_event", side_effect=RuntimeError(_STOP)),
            self.assertLogs("anisync.http") as logs,
        ):
            response = await create_app().test_client().get(_STOP.decode(), scope_base={"raw_path": _STOP})
        self.assertEqual(response.status_code, 503)
        self.assertIn("RuntimeError", "\n".join(logs.output))
        self.assertNotIn("install_token", "\n".join(logs.output))

    async def test_opted_in_subtitle_defers_the_first_play(self):
        user = {"uid": "uid", "tracking_events_enabled": True, "mal_access_token": "fake", "tracking_events_revision": "c"}
        with (
            patch("app.routes.subtitles.resolve_install", return_value=InstallAccess(user)),
            patch("app.routes.subtitles.enqueue_fallback") as enqueue,
            patch("app.routes.subtitles.claim_scrobble") as debounce,
            patch("app.routes.subtitles.sync_episode", new_callable=AsyncMock) as sync,
        ):
            response = await create_app().test_client().get("/install_token/subtitles/series/kitsu:42:2:7/file.json")
        self.assertEqual(await response.get_json(), {"subtitles": []})
        self.assertEqual(enqueue.call_args.args[:3], ("uid", "kitsu:42:2:7", "c"))
        debounce.assert_not_called()
        sync.assert_not_awaited()

    async def test_configure_opt_out_clears_durable_events_and_defaults_invalid_threshold(self):
        user = {"uid": "uid", "tracking_events_enabled": True, "tracking_events_revision": "old", "manifest_token": "tok"}
        with (
            isolated_configure_save(user) as save,
            patch("app.routes.ui.config_form.clear_user_events") as clear,
        ):
            await handle_configure_form(user, {"tracking_events_enabled": "false", "tracking_events_threshold": "bad"})
        self.assertFalse(save.writes[0][1]["$set"]["tracking_events_enabled"])
        self.assertEqual(user["tracking_events_threshold"], 75)
        self.assertNotEqual(user["tracking_events_revision"], "old")
        clear.assert_called_once_with("uid", "old")


NOW = datetime(2026, 12, 27, 12)


class TestPlayerEvents(unittest.TestCase):
    def setUp(self):
        self.sessions = MemoryCollection()
        self.enterContext(patch.object(store, "sessions", self.sessions))
        self.enterContext(patch.object(store.time, "sleep"))

    def send(self, action, position=100, now=NOW):
        return store.update_player("uid", "kitsu:42:7", "opt", action, position, 1000, _PARSED, "series", 80, now)

    def lose(self, times):
        real, left = self.sessions.replace_one, [times]

        def replace(query, doc):
            if left[0]:
                left[0] -= 1
                return SimpleNamespace(matched_count=0)
            return real(query, doc)

        return patch.object(self.sessions, "replace_one", side_effect=replace)

    def test_losing_every_try_drops_start_and_pause_but_not_stop(self):
        self.send("start")
        for action in ("start", "pause"):
            with self.lose(99):
                played, changed = self.send(action, 500, NOW + timedelta(seconds=1))
            self.assertEqual((played, changed), (None, False))
        with self.lose(99), self.assertRaises(store.PlayerSessionBusy):
            self.send("stop", 900, NOW + timedelta(seconds=1))
        with self.lose(store.PLAYER_TRIES):
            self.assertEqual(self.send("stop", 900, NOW + timedelta(seconds=1))[0]["state"], "stopped")

    def test_an_older_event_never_replaces_a_newer_one(self):
        self.send("start")
        self.send("pause", 600, NOW + timedelta(seconds=2))
        self.assertEqual(self.send("start", 300, NOW + timedelta(seconds=1)), (None, False))
        saved = self.sessions.find_one({})
        self.assertEqual((saved["state"], saved["current_time"]), ("paused", 600))
        self.send("stop", 950, NOW + timedelta(seconds=5))
        # A start that arrives late must not open a new play after the stop.
        self.assertEqual(self.send("start", 300, NOW + timedelta(seconds=4)), (None, False))
        self.assertEqual(self.sessions.find_one({})["state"], "stopped")
        self.assertEqual(self.send("start", 0, NOW + timedelta(seconds=6))[0]["state"], "playing")

    def test_a_late_stop_is_still_saved(self):
        self.send("start", now=NOW + timedelta(seconds=2))
        self.assertEqual(self.send("stop", 950, NOW)[0]["state"], "stopped")
        # It doesn't turn the clock back, so an older start still can't reopen the play.
        self.assertEqual(self.send("start", 5, NOW + timedelta(seconds=1)), (None, False))

    def test_an_older_event_still_brings_a_missing_duration(self):
        def newer(action, position):
            self.sessions.records.clear()
            store.update_player("uid", "kitsu:42:7", "opt", action, position, 0, _PARSED, "series", 80, NOW + timedelta(seconds=1))
            return self.sessions.find_one({})

        for action, position in (("pause", 5), ("start", 950)):
            before = newer(action, position)
            for losses in (0, 2):
                with self.lose(losses):
                    self.assertEqual(self.send("start" if action == "pause" else "pause", 600), (None, False))
            after = self.sessions.find_one({})
            self.assertEqual(after["duration"], 1000)
            for field in ("state", "current_time", "generation", "updated_at"):
                self.assertEqual(after[field], before[field])
            self.assertEqual("recoverable_at" in after, position == 950)
        before = newer("stop", 300)
        self.assertEqual(self.send("start", 600), (None, False))
        self.assertEqual(self.sessions.find_one({}), before)

    def test_a_pause_after_a_stop_is_ignored(self):
        self.send("start")
        self.send("stop", 300, NOW + timedelta(seconds=1))
        self.assertEqual(self.send("pause", 300, NOW + timedelta(seconds=2)), (None, False))
        self.assertEqual(self.send("stop", 300, NOW + timedelta(seconds=2))[0]["state"], "stopped")

    def test_a_dropped_event_changes_no_resume_point(self):
        user = {"uid": "uid", "tracking_events_revision": "opt"}
        with patch.object(playback_events, "store") as fake:
            fake.utc_now.return_value, fake.update_player.return_value = NOW, (None, False)
            for action in ("start", "pause"):
                parsed = playback_events.ParsedId(**_PARSED)
                self.assertEqual(playback_events.accept_player(user, "series", parsed, action, 100_000, 900_000), ([], None))
        for name in ("bump_resume", "enqueue_resume", "enqueue", "cancel_resume"):
            getattr(fake, name).assert_not_called()


class TestPlayerRoute(unittest.IsolatedAsyncioTestCase):
    async def test_the_log_names_the_reason_without_the_account(self):
        app = Quart(__name__)
        app.register_blueprint(event_routes.events_bp)
        with patch.object(event_routes, "_accept", side_effect=store.PlayerSessionBusy("stop")), \
             self.assertLogs("anisync.sync", "WARNING") as logs:
            response = await app.test_client().get("/abc123token/player/series/kitsu:42:7/action=stop&currentTime=9&duration=10.json")
        self.assertEqual(response.status_code, 503)
        self.assertIn("PlayerSessionBusy", logs.output[0])
        self.assertNotIn("abc123", logs.output[0])


class TestDefaultAndThreshold(unittest.TestCase):
    def test_new_account_has_events_on_revision_and_manifest_resources(self):
        from app.routes.manifest.builder import build_user_manifest
        from app.services.db import events as events_db

        db = mongomock.MongoClient()["anisync_a22_new"]
        col = db.get_collection("users")
        with patch.object(db_users, "users_collection", col):
            ok = db_users.insert_user({"uid": "new_u1"})
        self.assertTrue(ok)
        doc = col.find_one({"uid": "new_u1"})
        self.assertIs(doc["tracking_events_enabled"], True)
        self.assertTrue(doc.get("tracking_events_revision"))
        self.assertTrue(events_db.tracking_events_enabled(doc))

        manifest = build_user_manifest("new_u1", doc, schedule_recommendations=False)
        res_names = [r["name"] if isinstance(r, dict) else r for r in manifest["resources"]]
        self.assertIn("player", res_names)
        self.assertIn("library", res_names)

        # Guest stays off and has no player/library resources.
        with patch.object(db_users, "users_collection", col):
            db_users.insert_user({"uid": "guest_u1", "is_guest": True})
        guest = col.find_one({"uid": "guest_u1"})
        self.assertFalse(events_db.tracking_events_enabled(guest))
        guest_manifest = build_user_manifest("guest_u1", guest, schedule_recommendations=False)
        guest_res = [r["name"] if isinstance(r, dict) else r for r in guest_manifest["resources"]]
        self.assertNotIn("player", guest_res)
        self.assertNotIn("library", guest_res)

    def test_existing_account_without_choice_stays_off(self):
        from app.services.db import events as events_db

        # Existing accounts that never chose keep events off, so subtitle sync stays immediate.
        self.assertFalse(events_db.tracking_events_enabled({"uid": "u_unset"}))
        self.assertFalse(events_db.tracking_events_enabled({"uid": "u_off", "tracking_events_enabled": False}))
        self.assertTrue(events_db.tracking_events_enabled({"uid": "u_on", "tracking_events_enabled": True}))
        self.assertFalse(events_db.tracking_events_enabled({"uid": "g", "is_guest": True, "tracking_events_enabled": True}))
        self.assertFalse(hasattr(events_db, "enable_tracking_events_default"))

    def test_threshold_defaults_to_75(self):
        from app.services.progress_sync import DEFAULT_TRACKING_THRESHOLD, tracking_threshold

        self.assertEqual(DEFAULT_TRACKING_THRESHOLD, 75)
        self.assertEqual(tracking_threshold(None), 75)
        self.assertEqual(tracking_threshold("bad"), 75)
        self.assertEqual(tracking_threshold(85), 85)

    def test_guest_config_form_does_not_write_tracking_events_fields(self):
        from app.routes.ui.config_form import handle_configure_form
        from tests.support.config_page import isolated_configure_save

        guest = {"uid": "guest_u2", "is_guest": True, "manifest_token": "tok_g"}
        with isolated_configure_save(guest) as save:
            asyncio.run(
                handle_configure_form(
                    guest,
                    {"tracking_events_enabled": "true", "tracking_events_threshold": "90"},
                )
            )
        self.assertNotIn("tracking_events_enabled", guest)
        self.assertNotIn("tracking_events_revision", guest)
        self.assertNotIn("tracking_events_threshold", guest)
        for _sel, update in save.writes:
            set_fields = update.get("$set") or {}
            self.assertNotIn("tracking_events_enabled", set_fields)
            self.assertNotIn("tracking_events_revision", set_fields)
            self.assertNotIn("tracking_events_threshold", set_fields)
