import tests  # noqa: F401  isort: skip

import unittest
from unittest.mock import MagicMock, patch

from quart import Quart

from app.factory import create_app
from app.routes.auth.blueprint import auth_bp
from config import Config


class TestAccountAccess(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.app = create_app()

    async def test_unauthenticated_raw_uid_configure_redirects(self):
        """Accessing /al_<id>/configure with no session must redirect to / and not write session."""
        victim_user = {
            "uid": "al_12345",
            "anilist_id": "12345",
            "username": "Victim",
            "manifest_token": "secret_manifest_token_abc",
            "rpdb_api_key": "rpdb_secret_key",
        }

        # Mocking find_one in users_collection so manifest lookup returns None, but get_user finds it
        def mock_find_one(query, *args, **kwargs):
            if query.get("manifest_token") == "al_12345":
                return None
            if query.get("uid") == "al_12345":
                return dict(victim_user)
            return None

        with (
            patch("app.services.db.users.users_collection.find_one", side_effect=mock_find_one),
            patch("app.services.db.users_collection.find_one", side_effect=mock_find_one),
        ):
            async with self.app.test_client() as tc:
                resp = await tc.get("/al_12345/configure")
                self.assertEqual(resp.status_code, 302)
                self.assertIn("/", resp.headers.get("Location", ""))

    async def test_valid_manifest_token_configure_authenticates(self):
        """Accessing /<manifest_token>/configure authenticates and renders 200."""
        user = {
            "uid": "al_12345",
            "username": "LegitUser",
            "manifest_token": "valid_secret_token_123",
            "metadata_language": "eng",
        }

        def mock_find_one(query, *args, **kwargs):
            if query.get("manifest_token") == "valid_secret_token_123":
                return dict(user)
            if query.get("uid") == "al_12345":
                return dict(user)
            return None

        with (
            patch("app.services.db.users.users_collection.find_one", side_effect=mock_find_one),
            patch("app.services.db.users_collection.find_one", side_effect=mock_find_one),
        ):
            async with self.app.test_client() as tc:
                resp = await tc.get("/valid_secret_token_123/configure")
                self.assertEqual(resp.status_code, 200)

    async def test_legacy_uid_matching_session_allows_configure(self):
        """If the browser session already owns the legacy uid, configure allows it."""
        user = {
            "uid": "al_12345",
            "username": "OAuthUser",
            "manifest_token": "some_tok",
        }
        mock_session = {"user": {"uid": "al_12345", "username": "OAuthUser"}}

        def mock_find_one(query, *args, **kwargs):
            if query.get("manifest_token") == "al_12345":
                return None
            if query.get("uid") == "al_12345":
                return dict(user)
            return None

        with (
            patch("app.services.db.users.users_collection.find_one", side_effect=mock_find_one),
            patch("app.services.db.users_collection.find_one", side_effect=mock_find_one),
            patch("app.routes.ui.routes.session", mock_session),
        ):
            async with self.app.test_client() as tc:
                resp = await tc.get("/al_12345/configure")
                self.assertEqual(resp.status_code, 200)

    async def test_guest_existing_vs_unknown(self):
        """Existing guest works; unknown guest redirects without auto-provisioning."""
        guest_doc = {
            "uid": "guest_existing_123",
            "is_guest": True,
            "username": "Guest User",
            "manifest_token": "guest_token_123",
        }

        def mock_find_one(query, *args, **kwargs):
            if query.get("uid") == "guest_existing_123" and query.get("is_guest"):
                return dict(guest_doc)
            if query.get("uid") == "guest_existing_123":
                return dict(guest_doc)
            return None

        with (
            patch("app.services.db.users.users_collection.find_one", side_effect=mock_find_one),
            patch("app.services.db.users_collection.find_one", side_effect=mock_find_one),
        ):
            async with self.app.test_client() as tc:
                # Raw guest uid links no longer open settings (6b): only the guest's manifest token does
                resp_ok = await tc.get("/guest_existing_123/configure")
                self.assertEqual(resp_ok.status_code, 302)

                # Unknown guest -> 302 redirect
                resp_bad = await tc.get("/guest_unknown_999/configure")
                self.assertEqual(resp_bad.status_code, 302)
                self.assertIn("/", resp_bad.headers.get("Location", ""))

    async def test_post_configure_requires_manifest_token(self):
        """POST /configure without session cookie only accepts manifest_token, not user_id."""
        user = {
            "uid": "al_12345",
            "manifest_token": "valid_token_post",
            "username": "TokenUser",
        }
        mock_session = {}

        def mock_find_one(query, *args, **kwargs):
            if query.get("manifest_token") == "valid_token_post":
                return dict(user)
            if query.get("uid") == "al_12345":
                return dict(user)
            return None

        with (
            patch("app.services.db.users.users_collection.find_one", side_effect=mock_find_one),
            patch("app.services.db.users_collection.find_one", side_effect=mock_find_one),
            patch("app.routes.ui.routes.session", mock_session),
            patch("app.routes.ui.routes.handle_configure_form", return_value={"status": "success"}) as handler,
        ):
            async with self.app.test_client() as tc:
                # POST with only user_id -> 401 or redirect
                resp_bad = await tc.post("/configure", form={"user_id": "al_12345"})
                self.assertIn(resp_bad.status_code, (401, 302))

                # POST with a non-guest manifest_token alone cannot save (6b: sign-in required)
                resp_good = await tc.post("/configure", form={"manifest_token": "valid_token_post"})
                self.assertIn(resp_good.status_code, (200, 302, 401, 403))
                handler.assert_not_called()

    async def test_unauthenticated_delete_account_rejected(self):
        """POST /delete-account without session deletes nothing and redirects."""
        mock_delete_many = MagicMock()
        mock_session = {}
        with (
            patch("app.services.db.users.users_collection.delete_many", mock_delete_many),
            patch("app.services.db.users_collection.delete_many", mock_delete_many),
            patch("app.routes.ui.routes.session", mock_session),
        ):
            from config import Config

            same_origin = {"Host": Config.REDIRECT_URL, "Origin": f"{Config.PROTOCOL}://{Config.REDIRECT_URL}"}
            async with self.app.test_client() as tc:
                resp = await tc.post("/delete-account", form={"user_id": "al_victim_123"}, headers=same_origin)
                self.assertEqual(resp.status_code, 302)
                mock_delete_many.assert_not_called()

    async def test_cross_account_delete_prevented(self):
        """POST /delete-account deletes only the signed-in owner, whatever ids are posted."""
        user_a = {"_id": "doc_A", "uid": "user_A", "username": "UserA", "manifest_token": "tok_A"}
        users = MagicMock()
        db = MagicMock()
        with (
            patch("app.routes.ui.routes.owning_user", return_value=dict(user_a)),
            patch("app.routes.ui.routes.session", {"user": {"uid": "user_A"}}),
            patch("app.services.db.account_cleanup.clear_accounts"),
            patch("app.services.db.users_collection", users),
            patch("app.services.db.db", db),
        ):
            from config import Config

            same_origin = {"Host": Config.REDIRECT_URL, "Origin": f"{Config.PROTOCOL}://{Config.REDIRECT_URL}"}
            async with self.app.test_client() as tc:
                resp = await tc.post("/delete-account", form={"user_id": "user_B", "manifest_token": "tok_B"}, headers=same_origin)
                self.assertEqual(resp.status_code, 302)
        users.delete_one.assert_called_once()
        selector = users.delete_one.call_args.args[0]
        self.assertNotIn("user_B", str(selector))
        self.assertNotIn("tok_B", str(db.mock_calls))
        db.get_collection.return_value.delete_many.assert_any_call({"uid": {"$in": ["user_A", "tok_A"]}})


class TestSameOriginChecks(unittest.IsolatedAsyncioTestCase):
    async def test_destructive_posts_require_same_origin_or_referer(self):
        from app.routes.ui.routes import ui_bp

        app = Quart(__name__)
        app.secret_key = "test-secret"
        app.register_blueprint(auth_bp)
        app.register_blueprint(ui_bp)
        host = Config.REDIRECT_URL
        origin = f"{Config.PROTOCOL}://{host}"
        client = app.test_client()

        for path in ("/delete-account", "/disconnect-mal", "/disconnect-anilist", "/disconnect-simkl"):
            with self.subTest(path=path):
                # Cross-origin POST refused with 403.
                r_bad = await client.post(path, headers={"Host": host, "Origin": "https://evil.example"})
                self.assertEqual(r_bad.status_code, 403)

                # Missing both Origin and Referer refused with 403 (matches /disconnect-kitsu).
                r_none = await client.post(path, headers={"Host": host})
                self.assertEqual(r_none.status_code, 403)

                # Same-origin Origin passes the check (hits unauthenticated redirect, not 403).
                r_ok = await client.post(path, headers={"Host": host, "Origin": origin})
                self.assertNotEqual(r_ok.status_code, 403)

                # No Origin, same-origin Referer passes the check.
                r_ref = await client.post(path, headers={"Host": host, "Referer": f"{origin}/configure"})
                self.assertNotEqual(r_ref.status_code, 403)

        # Legacy host in ADDON_LEGACY_HOSTS works when Host + Origin match it.
        with patch.object(Config, "ADDON_LEGACY_HOSTS", ("legacy.example",)):
            r_legacy = await client.post(
                "/disconnect-mal",
                headers={"Host": "legacy.example", "Origin": f"{Config.PROTOCOL}://legacy.example"},
            )
            self.assertNotEqual(r_legacy.status_code, 403)
