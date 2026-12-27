import tests  # noqa: F401  isort: skip

import unittest
from contextlib import nullcontext
from datetime import UTC, datetime
from unittest.mock import MagicMock, Mock, patch

from quart.sessions import SecureCookieSessionInterface

from app.factory import create_app
from app.routes.auth import helpers
from app.routes.ui import routes


class ConfigureSignIn(unittest.IsolatedAsyncioTestCase):
    async def test_manifest_and_post_do_not_create_account_session(self):
        app = create_app()
        app.session_interface = SecureCookieSessionInterface()
        app.config['SESSION_COOKIE_SECURE'] = False
        user = {"uid": "12345", "manifest_token": "manifestsecret", "mal_id": "27", "name": "private_tracker_name_3294"}
        collection = Mock()
        collection.find_one.return_value = None
        with (
            patch.object(routes, "get_user_by_manifest_token", return_value=user),
            patch.object(routes, "grants", return_value=collection),
            patch.object(routes, "tracker_authorities", return_value={}),
            patch.object(routes, "handle_configure_form") as save,
        ):
            client = app.test_client()
            response = await client.get("/manifestsecret/configure")
            body = await response.get_data(as_text=True)
            self.assertIn("Sign in to configure AniSync", body)
            self.assertIn("MyAnimeList", body)
            self.assertNotIn("private_tracker_name_3294", body)
            self.assertEqual(response.headers["Referrer-Policy"], "no-referrer")
            response = await client.post("/configure", form={"manifest_token": "manifestsecret"})
            self.assertEqual(response.status_code, 403)
            async with client.session_transaction() as sess:
                self.assertNotIn("user", sess)
            save.assert_not_called()

    async def test_guest_only_enters_with_current_token(self):
        app = create_app()
        app.session_interface = SecureCookieSessionInterface()
        app.config['SESSION_COOKIE_SECURE'] = False
        user = {"uid": "guest_existing", "manifest_token": "guesttoken", "is_guest": True}
        with (
            patch.object(routes, "get_user_by_manifest_token", side_effect=lambda key: user if key == "guesttoken" else None),
            patch.object(routes, "get_user", return_value=user),
            patch.object(routes, "_render", return_value="settings"),
            patch.object(routes, "get_kitsu_grant", return_value=None),
        ):
            client = app.test_client()
            self.assertEqual((await client.get("/guest_existing/configure")).status_code, 302)
            self.assertEqual((await client.get("/guesttoken/configure")).status_code, 200)
            async with client.session_transaction() as sess:
                self.assertEqual(sess["playback_auth"]["provider"], "guest_settings")


    async def test_tracker_proof_opens_settings_and_other_link_keeps_it(self):
        app = create_app()
        app.session_interface = SecureCookieSessionInterface()
        app.config["SESSION_COOKIE_SECURE"] = False
        owner = {"uid": "12345", "manifest_token": "owner_token", "last_profile_sync": datetime.now(UTC).replace(tzinfo=None)}
        other = {"uid": "54321", "manifest_token": "other_token", "mal_id": "234"}
        proof = {"uid": "12345", "provider": "mal", "identity": "123"}
        collection = Mock(find_one=Mock(return_value=None))
        with (
            patch.object(routes, "get_user", return_value=owner),
            patch.object(routes, "get_user_by_manifest_token", side_effect=lambda key: owner if key == "owner_token" else other),
            patch.object(routes, "grants", return_value=collection),
            patch.object(routes, "tracker_authorities", return_value={}),
            patch("app.routes.auth.access.owns_account", side_effect=lambda user, _: user["uid"] == owner["uid"]),
            patch.object(routes, "owns_account", return_value=True),
            patch.object(routes, "get_kitsu_grant", return_value=None),
            patch.object(routes, "_render", return_value="settings"),
        ):
            client = app.test_client()
            async with client.session_transaction() as browser:
                browser["user"] = {"uid": owner["uid"]}
                browser["playback_auth"] = proof
            response = await client.get("/owner_token/configure")
            self.assertEqual(await response.get_data(as_text=True), "settings")
            response = await client.get("/other_token/configure")
            self.assertIn("Sign in to configure AniSync", await response.get_data(as_text=True))
            async with client.session_transaction() as browser:
                self.assertEqual(browser["user"]["uid"], owner["uid"])
                self.assertEqual(browser["playback_auth"], proof)


class TrackerConnection(unittest.TestCase):
    def test_existing_identity_receives_proof_only_after_save(self):
        user = {"uid": "randomuid", "mal_id": "27", "mal_token_expired": True}
        users = MagicMock()
        users.distinct.return_value = []
        users.find.return_value.limit.return_value = [user]
        users.find_one.return_value = user
        browser = {}
        attempt = {"target_uid": None, "intent": "signin"}

        def save(provider, original, updated):
            self.assertEqual(original, user)
            self.assertEqual(updated["mal_access_token"], "fresh")
            self.assertNotIn("user", browser)
            return True

        with (
            patch.object(helpers.db, "get_collection", return_value=users),
            patch("app.routes.auth.tracker_transfers.db", MagicMock()),
            patch.object(helpers, "account_lock", side_effect=lambda _: nullcontext()),
            patch.object(helpers, "save_tracker_connection", side_effect=save),
            patch.object(helpers, "remember_tracker_authority") as remember,
        ):
            with helpers.resolve_or_create_user(browser, attempt, "mal", "27") as (uid, updated):
                self.assertEqual(uid, "randomuid")
                updated["mal_access_token"] = "fresh"
            self.assertEqual(browser["playback_auth"], {"uid": "randomuid", "provider": "mal", "identity": "27"})
            self.assertEqual(remember.call_args.kwargs["trusted_link"], ("mal", "27"))

    def test_manifest_proof_cannot_start_linking(self):
        browser = {"user": {"uid": "123"}, "playback_auth": {"uid": "123", "provider": "manifest"}}
        with patch.object(helpers, "owning_user", return_value=None):
            with self.assertRaises(helpers.TrackerSignInRequired):
                helpers.start_tracker_attempt(browser, "anilist", "link")

    def test_owning_session_can_link_an_unbound_tracker(self):
        user = {"uid": "randomuid", "mal_id": "27", "mal_access_token": "old"}
        browser = {"user": {"uid": "randomuid"}, "playback_auth": {"uid": "randomuid", "provider": "mal", "identity": "27"}}
        users = MagicMock()
        users.distinct.return_value = []
        users.find_one.return_value = user
        users.find.return_value.limit.return_value = []
        attempt = {"target_uid": "randomuid", "intent": "link"}
        with (
            patch.object(helpers.db, "get_collection", return_value=users),
            patch("app.routes.auth.tracker_transfers.db", MagicMock()),
            patch.object(helpers, "account_lock", side_effect=lambda _: nullcontext()),
            patch.object(helpers, "owns_account", return_value=True),
            patch.object(helpers, "save_tracker_connection", return_value=True),
            patch.object(helpers, "remember_tracker_authority") as pin,
        ):
            with helpers.resolve_or_create_user(browser, attempt, "anilist", "141") as (uid, updated):
                self.assertEqual(uid, user["uid"])
                updated.update(anilist_id="141", anilist_token="new")
        pin.assert_called_once()
        self.assertEqual(browser["playback_auth"]["identity"], "141")

    def test_pinned_identity_is_recoverable_when_older_disconnect_removed_field(self):
        users = MagicMock()
        users.distinct.return_value = ["randomuid"]
        with patch.object(helpers.db, "get_collection", return_value=users):
            query = helpers._identity_query("simkl", "27")
        self.assertIn({"uid": {"$in": ["randomuid"]}, "simkl_id": {"$in": [None, ""]}}, query["$or"])
