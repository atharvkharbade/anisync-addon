import tests  # noqa: F401  isort: skip

import asyncio
import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from quart import Quart

from app.lib import mongo_session
from app.routes import events as event_routes
from app.routes.auth import helpers, playback, tracker_transfers
from app.services import db as db_package
from app.services import playback_events
from app.services.db import events as store
from app.services.db import playback_grants
from tests.test_v160_phase4_jobs import _PARSED, MemoryCollection
from tests.test_v160_phase7b_claims import TestTrackerClaims, X, Y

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


class TestSessions(unittest.TestCase):
    def setUp(self):
        self.docs = {}
        self.collection = Mock()
        self.collection.find_one.side_effect = lambda q: self.docs.get(q["sid"])
        self.collection.delete_many.side_effect = lambda q: [self.docs.pop(sid, None) for sid in q["sid"]["$in"]]
        self.collection.update_one.side_effect = self.update
        self.enterContext(patch.object(db_package, "db", Mock(get_collection=Mock(return_value=self.collection))))
        self.app = Quart(__name__)
        self.interface = mongo_session.MongoSessionInterface()

    def update(self, query, change, upsert=False):
        found = query["sid"] in self.docs
        if found or upsert:
            self.docs[query["sid"]] = {**self.docs.get(query["sid"], {}), **query, **change["$set"]}
        return SimpleNamespace(matched_count=int(found))

    def open(self, sid=None):
        return self.interface.open_session(self.app, SimpleNamespace(path="/x", cookies={"session": sid} if sid else {}))

    def save(self, session):
        response = Mock()
        self.interface.save_session(self.app, session, response)
        return response

    def signed_in(self):
        session = self.open()
        session["user"] = {"uid": "7"}
        self.save(session).set_cookie.assert_called_once()
        return session.sid

    def test_a_late_save_does_not_undo_a_sign_out(self):
        sid = self.signed_in()
        late, leaving = self.open(sid), self.open(sid)
        leaving.clear()
        leaving.rotate()
        leaving["_flashes"] = ["Logged out."]
        self.save(leaving).set_cookie.assert_called_once()
        late["install_link_csrf"] = "x"
        response = self.save(late)
        self.assertNotIn(mongo_session.hashed_sid(sid), self.docs)
        response.set_cookie.assert_not_called()
        self.assertNotIn("user", self.open(sid))

    def test_normal_saves_still_work(self):
        sid = self.signed_in()
        session = self.open(sid)
        session["theme"] = "dark"
        self.save(session).set_cookie.assert_called_once()
        session = self.open(sid)
        self.assertEqual((session["user"], session["theme"]), ({"uid": "7"}, "dark"))
        session.rotate()
        self.save(session).set_cookie.assert_called_once()
        self.assertEqual(self.open(session.sid)["user"], {"uid": "7"})
        self.assertNotIn("user", self.open(sid))

    def test_an_old_cookie_never_reuses_its_session_id(self):
        sid = self.signed_in()
        late = self.open(sid)
        self.docs.clear()
        other = self.open(sid)
        self.assertNotEqual(other.sid, sid)
        other["x"] = 1
        self.save(other)
        late["y"] = 1
        self.save(late)
        self.assertNotIn("'uid'", str(self.docs))

    def test_message_survives_only_when_the_account_is_gone(self):
        for account, kept in ((None, True), ({"uid": "7"}, False)):
            session = self.open(self.signed_in())
            self.docs.clear()
            with patch.object(helpers, "exact_user", return_value=account):
                helpers.forget_deleted_account(session)
            session["_flashes"] = ["Could not finish."]
            self.assertEqual(self.save(session).set_cookie.called, kept)
            # Either way the old sign-in doesn't come back.
            self.assertNotIn("'uid'", str(self.docs))


class TestWebsocket(unittest.IsolatedAsyncioTestCase):
    async def test_unknown_websocket_is_refused_without_an_error(self):
        app = Quart(__name__)
        app.session_interface = mongo_session.MongoSessionInterface()
        sent = []
        scope = {"type": "websocket", "path": "/wisp/", "raw_path": b"/wisp/", "query_string": b"", "headers": [],
                 "scheme": "ws", "root_path": "", "subprotocols": [], "http_version": "1.1", "asgi": {"version": "3.0"},
                 "extensions": {"websocket.http.response": {}}}
        incoming = [{"type": "websocket.connect"}]

        async def receive():
            return incoming.pop() if incoming else await asyncio.Event().wait()

        await asyncio.wait_for(app(scope, receive, AsyncMock(side_effect=sent.append)), 5)
        self.assertEqual(sent[0]["status"], 404)


class TestTrackerMove(unittest.TestCase):
    def test_choices_move_with_the_tracker(self):
        user = {"uid": "1", "mal_id": "27", "mal_access_token": "t"}
        fields = tracker_transfers._move_fields(user, "mal", "27")
        self.assertEqual((fields["mal_enabled"], fields["mal_sync_progress"]), (True, True))
        fields = tracker_transfers._move_fields({**user, "mal_enabled": False, "mal_sync_progress": False}, "mal", "27")
        self.assertEqual((fields["mal_enabled"], fields["mal_sync_progress"]), (False, False))

    def test_accounts_named_after_a_tracker_keep_it(self):
        self.assertTrue(helpers.made_with({"uid": "al_18"}, "anilist"))
        self.assertTrue(helpers.made_with({"uid": "simkl_5"}, "simkl"))
        for uid, provider in (("al_18", "mal"), ("al_18", "kitsu"), ("18", "anilist")):
            self.assertFalse(helpers.made_with({"uid": uid}, provider))


class TestMessage(unittest.IsolatedAsyncioTestCase):
    def test_bind_tells_a_wrong_login_from_other_conflicts(self):
        grants = Mock()
        for owned in (None, {"_id": "other", "login_enabled": True}, {"_id": "me", "login_enabled": False}):
            grants.find_one.return_value = owned
            with patch.object(playback_grants, "grants", return_value=grants), \
                 self.assertRaises(playback_grants.LoginNotConnected):
                playback_grants.bind("nuvio", "id", {}, None, None, expected_signin_uid="me")
        grants.find_one.return_value = {"_id": "other", "login_enabled": True}
        with patch.object(playback_grants, "grants", return_value=grants), \
             self.assertRaises(playback_grants.LinkConflict) as caught:
            playback_grants.bind("nuvio", "id", {}, "me", None)
        self.assertNotIsInstance(caught.exception, playback_grants.LoginNotConnected)

    def test_responses(self):
        body, status, _ = playback.connect_error(playback_grants.LoginNotConnected(), "Nuvio profile")
        self.assertEqual(status, 409)
        self.assertEqual(body["error"], "This Nuvio profile isn't connected to this AniSync account. "
                         "Choose the Nuvio profile you connected, or sign in another way.")
        body, status, _ = playback.connect_error(playback_grants.LinkConflict(), "Nuvio profile")
        self.assertEqual((status, body["error"]), (409, playback.FAILURE))


class TestMovePanel(TestTrackerClaims):
    """Only the tests below; the inherited ones run in their own module."""

    async def test_moved_tracker_follows_the_other_accounts_choice(self):
        for source, target, expected in (
            ({}, {"mal_enabled": False, "mal_sync_progress": False}, (True, True)),
            ({"mal_enabled": True, "mal_sync_progress": False}, {"mal_enabled": False}, (True, False)),
            ({"mal_enabled": False, "mal_token_expired": True}, {}, (True, True)),
        ):
            for action, login in (("move", {"simkl_id": "55", "simkl_access_token": "s"}), ("keep", {})):
                with self.subTest(action=action, source=source):
                    self.patches.close()
                    self.setUp()
                    self.users.update_one({"uid": X}, {"$set": {**source, **login}})
                    if target:
                        self.users.update_one({"uid": Y}, {"$set": target})
                    await self.collision()
                    await self.submit(action)
                    user = self.users.find_one({"uid": Y})
                    self.assertEqual(user["mal_access_token"], "fresh-access")
                    self.assertEqual((user["mal_enabled"], user["mal_sync_progress"]), expected)


for name in dir(TestTrackerClaims):
    if name.startswith("test"):
        setattr(TestMovePanel, name, None)
del TestTrackerClaims
