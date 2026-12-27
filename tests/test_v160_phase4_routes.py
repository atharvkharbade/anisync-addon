import tests  # noqa: F401  isort: skip

import unittest
from unittest.mock import AsyncMock, patch
from urllib.parse import quote

from tests.phase6a_test_support import isolated_configure_save

from app.factory import create_app
from app.lib.log import redact
from app.routes.events import parse_event_path
from app.routes.install_access import InstallAccess
from app.routes.manifest.builder import build_base_manifest, build_user_manifest
from app.routes.ui.config_form import handle_configure_form
from app.services.progress_sync import ParsedId, parse_stremio_id, tracking_threshold
from config import Config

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
