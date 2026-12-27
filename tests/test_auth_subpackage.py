import tests  # noqa: F401  isort: skip

import unittest
from contextlib import nullcontext
from unittest.mock import patch, MagicMock

from app.factory import create_app
import app.routes.auth as auth_pkg
from app.routes.auth import resolve_or_create_user


class TestAuthSubpackage(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = create_app()

    def test_reexports(self):
        expected_symbols = [
            "auth_bp",
            "logout",
            "authorize_mal",
            "mal_callback",
            "refresh_mal",
            "disconnect_mal",
            "authorize_anilist",
            "anilist_callback",
            "anilist_save",
            "disconnect_anilist",
            "authorize_simkl",
            "simkl_callback",
            "disconnect_simkl",
            "resolve_or_create_user",
        ]
        for sym in expected_symbols:
            self.assertTrue(hasattr(auth_pkg, sym), f"Missing {sym} on app.routes.auth")

    def test_submodules_exist(self):
        import app.routes.auth.blueprint as blueprint
        import app.routes.auth.helpers as helpers
        import app.routes.auth.session as session_mod
        import app.routes.auth.mal as mal_mod
        import app.routes.auth.anilist as anilist_mod
        import app.routes.auth.simkl as simkl_mod

        self.assertIsNotNone(blueprint.auth_bp)
        self.assertTrue(callable(helpers.resolve_or_create_user))
        self.assertTrue(callable(session_mod.logout))
        self.assertTrue(callable(mal_mod.authorize_mal))
        self.assertTrue(callable(anilist_mod.authorize_anilist))
        self.assertTrue(callable(simkl_mod.authorize_simkl))

    def test_routes_registered_on_blueprint(self):
        rules = [rule.endpoint for rule in self.app.url_map.iter_rules()]
        expected_endpoints = [
            "auth.authorize_mal",
            "auth.mal_callback",
            "auth.refresh_mal",
            "auth.disconnect_mal",
            "auth.logout",
            "auth.authorize_anilist",
            "auth.anilist_callback",
            "auth.anilist_save",
            "auth.disconnect_anilist",
            "auth.authorize_simkl",
            "auth.simkl_callback",
            "auth.disconnect_simkl",
        ]
        for ep in expected_endpoints:
            self.assertIn(ep, rules, f"Endpoint {ep} not registered on url_map")

    def test_resolve_or_create_user_with_existing_session(self):
        from app.routes.auth import helpers

        target = {"uid": "12345", "name": "Test"}
        fake_session = {"user": {"uid": "12345"}}
        users = MagicMock()
        users.distinct.return_value = []
        users.find_one.return_value = target
        users.find.return_value.limit.return_value = []
        with (
            patch.object(helpers.db, "get_collection", return_value=users),
            patch("app.routes.auth.tracker_transfers.db", MagicMock()),
            patch.object(helpers, "account_lock", return_value=nullcontext()),
            patch.object(helpers, "owns_account", return_value=True),
            patch.object(helpers, "save_tracker_connection", return_value=True),
            patch.object(helpers, "remember_tracker_authority"),
        ):
            with resolve_or_create_user(fake_session, {"target_uid": "12345", "intent": "link"}, "mal", "99") as (uid, user):
                self.assertEqual(uid, "12345")
                self.assertEqual(user["name"], "Test")

    def test_resolve_or_create_user_with_guest_session(self):
        from app.routes.auth import helpers

        fake_session = {"user": {"uid": "guest_abc"}}
        users = MagicMock()
        users.distinct.return_value = []
        users.find.return_value.limit.return_value = []
        users.find_one.return_value = None
        with (
            patch.object(helpers.db, "get_collection", return_value=users),
            patch("app.routes.auth.tracker_transfers.db", MagicMock()),
            patch.object(helpers, "account_lock", return_value=nullcontext()),
            patch.object(helpers, "save_tracker_connection", return_value=True),
            patch.object(helpers, "remember_tracker_authority"),
        ):
            attempt = {"target_uid": None, "intent": "signin", "guest_uid": "guest_abc"}
            with resolve_or_create_user(fake_session, attempt, "mal", "123456") as (uid, user):
                self.assertEqual(uid, "123456")
                user.update(uid=uid, mal_id="123456", mal_access_token="token")
            self.assertEqual(fake_session["user"]["uid"], "123456")
            users.delete_one.assert_called_once_with({"uid": "guest_abc", "is_guest": True})

    async def test_logout_route(self):
        client = self.app.test_client()
        resp = await client.get("/logout")
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(resp.headers["Location"], "/")

    async def test_authorize_anilist_redirect(self):
        client = self.app.test_client()
        resp = await client.get("/authorize-anilist")
        self.assertEqual(resp.status_code, 302)
        self.assertIn("anilist.co/api/v2/oauth/authorize", resp.headers["Location"])

    async def test_authorize_simkl_redirect(self):
        # Pinned: Simkl Auth v2 moves the login to /oauth2/.
        with patch("config.Config.SIMKL_AUTH_V2_ENABLED", False):
            client = self.app.test_client()
            resp = await client.get("/authorize-simkl")
        self.assertEqual(resp.status_code, 302)
        self.assertIn("simkl.com/oauth/authorize", resp.headers["Location"])

    async def test_authorize_simkl_redirect_v2(self):
        with patch("config.Config.SIMKL_AUTH_V2_ENABLED", True), \
                patch("config.Config.SIMKL_V2_CLIENT_ID", "v2-client"), \
                patch("config.Config.SIMKL_V2_CLIENT_SECRET", "v2-secret"):
            client = self.app.test_client()
            resp = await client.get("/authorize-simkl")
        self.assertEqual(resp.status_code, 302)
        location = resp.headers["Location"]
        self.assertIn("simkl.com/oauth2/authorize", location)
        self.assertIn("code_challenge_method=S256", location)

    async def test_authorize_mal_renders(self):
        client = self.app.test_client()
        resp = await client.get("/authorization")
        self.assertEqual(resp.status_code, 200)
        body = await resp.get_data(as_text=True)
        self.assertIn("MyAnimeList", body)

    def test_mongo_session_rotate(self):
        from app.lib.mongo_session import MongoSession
        sess = MongoSession({"user": {"uid": "123"}}, sid="old-sid-123")
        self.assertEqual(sess.sid, "old-sid-123")
        new_sid = sess.rotate()
        self.assertNotEqual(new_sid, "old-sid-123")
        self.assertEqual(sess.sid, new_sid)
        self.assertTrue(sess.modified)

    async def test_disconnect_routes_post(self):
        from config import Config

        same_origin = {"Host": Config.REDIRECT_URL, "Origin": f"{Config.PROTOCOL}://{Config.REDIRECT_URL}"}
        client = self.app.test_client()
        for route in ["/disconnect-mal", "/disconnect-anilist", "/disconnect-simkl"]:
            resp = await client.post(route, headers=same_origin)
            # When not logged in, redirects to index (302), NOT 405 Method Not Allowed
            self.assertEqual(resp.status_code, 302, f"{route} did not accept POST")

    async def test_disconnect_routes_get_requires_confirm(self):
        client = self.app.test_client()
        # When logged in, unconfirmed GET redirects to configure without disconnecting
        fake_user = {"uid": "test_user_confirm", "mal_access_token": "token123"}
        with patch("app.routes.auth.mal.session", {"user": {"uid": "test_user_confirm"}}), \
             patch("app.routes.auth.mal.owning_user", return_value=fake_user), \
             patch("app.routes.auth.mal.save_tracker_connection") as mock_store:
            resp = await client.get("/disconnect-mal")
            self.assertEqual(resp.status_code, 302)
            self.assertEqual(resp.headers["Location"], "/configure#accounts")
            mock_store.assert_not_called()

        # A GET never disconnects, even with the old confirm parameter
        with patch("app.routes.auth.mal.session", {"user": {"uid": "test_user_confirm"}}), \
             patch("app.routes.auth.mal.owning_user", return_value=fake_user), \
             patch("app.routes.auth.mal.save_tracker_connection") as mock_store:
            resp = await client.get("/disconnect-mal?confirm=1")
            self.assertEqual(resp.status_code, 302)
            mock_store.assert_not_called()

        # The configure page submits a POST, which disconnects
        from config import Config

        same_origin = {"Host": Config.REDIRECT_URL, "Origin": f"{Config.PROTOCOL}://{Config.REDIRECT_URL}"}
        with patch("app.routes.auth.mal.session", {"user": {"uid": "test_user_confirm"}}), \
             patch("app.routes.auth.mal.owning_user", return_value=fake_user), \
             patch("app.routes.auth.mal.save_tracker_connection") as mock_store:
            resp = await client.post("/disconnect-mal", headers=same_origin)
            self.assertEqual(resp.status_code, 302)
            mock_store.assert_called()

    async def test_trusted_proxy_validation(self):
        from app.routes.utils import _is_trusted_proxy
        self.assertTrue(_is_trusted_proxy("127.0.0.1"))
        self.assertTrue(_is_trusted_proxy("::1"))
        self.assertTrue(_is_trusted_proxy("172.18.0.1"))
        self.assertTrue(_is_trusted_proxy("10.0.0.1"))
        self.assertTrue(_is_trusted_proxy("192.168.1.1"))
        self.assertFalse(_is_trusted_proxy("8.8.8.8"))
        self.assertFalse(_is_trusted_proxy("1.1.1.1"))


if __name__ == "__main__":
    unittest.main()
