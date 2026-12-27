import tests  # noqa: F401  isort: skip

import json
import re
import unittest
from unittest.mock import patch

from app.factory import create_app
from config import Config


class TestPrivacy(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.app = create_app()

    async def test_policy_uses_effective_settings_and_never_exposes_host_config(self):
        settings = {
            "DEBUG": True,
            "LOG_FORMAT": "json",
            "LOG_HTTP_CALLS": "all",
            "LOG_ACCESS": "off",
            "LOG_RETENTION_DAYS": 14,
            "MONGO_URI": "mongodb://user:fake-sensitive-value@db.example.invalid",
            "SIMKL_CLIENT_SECRET": "fake-simkl-secret",
            "CUSTOM_JIKAN_URL": "https://custom.example.invalid",
        }
        with patch.multiple(Config, **settings):
            response = await self.app.test_client().get("/privacy.json")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["Cache-Control"], "public, max-age=300")
        policy = await response.get_json()
        self.assertEqual(policy["log_http_calls"], "all")
        self.assertEqual(policy["log_access"], "off")
        self.assertEqual(policy["retention_days"], 14)
        self.assertEqual(policy["log_format"], "text")
        self.assertIn("INFO HTTP", policy["examples"]["request"])
        payload = json.dumps(policy)
        self.assertNotRegex(payload, re.compile(r"[a-z0-9-]+\.(?:com|net|org|io|invalid|app|tv)\b", re.I))
        for private in ("mongodb://", "fake-sensitive-value", "fake-simkl-secret"):
            self.assertNotIn(private, payload)

    async def test_html_and_json_are_public_and_session_independent(self):
        with patch("app.services.db.db") as db:
            for path in ("/privacy", "/privacy.json"):
                with self.subTest(path=path):
                    anonymous = await self.app.test_client().get(path)
                    with_cookie = self.app.test_client()
                    with_cookie.set_cookie("localhost", self.app.config["SESSION_COOKIE_NAME"], "known-session")
                    logged_in = await with_cookie.get(path, headers={"X-Correlation-Id": "private-request"})
                    self.assertEqual(anonymous.status_code, 200)
                    self.assertEqual(logged_in.status_code, 200)
                    self.assertNotIn("Set-Cookie", logged_in.headers)
                    self.assertNotIn("X-Correlation-Id", logged_in.headers)
                    self.assertEqual(logged_in.headers["Cache-Control"], "public, max-age=300")
                    self.assertEqual(await anonymous.get_data(), await logged_in.get_data())
            db.get_collection.assert_not_called()

    async def test_delete_clears_status_cache_aliases_and_canonical_debounce(self):
        user = {"uid": "known_user", "manifest_token": "known_manifest"}
        with (
            patch("app.routes.ui.routes.get_user", return_value=user),
            patch("app.routes.ui.routes.owning_user", return_value=user),
            patch("app.routes.ui.routes.session", {"user": {"uid": user["uid"]}}),
            patch("app.routes.ui.routes.flash"),
            patch("app.services.db.users_collection") as users,
            patch("app.services.db.db") as db,
        ):
            users.find.return_value = [user]
            from config import Config

            same_origin = {"Host": Config.REDIRECT_URL, "Origin": f"{Config.PROTOCOL}://{Config.REDIRECT_URL}"}
            response = await self.app.test_client().post("/delete-account", headers=same_origin)
            self.assertEqual(response.status_code, 302)
            db.get_collection.assert_any_call("user_anime_status_cache")
            db.get_collection.assert_any_call("scrobble_debounce")
            db.get_collection.return_value.delete_many.assert_any_call(
                {"uid": {"$in": ["known_user", "known_manifest"]}}
            )
            db.get_collection.return_value.delete_many.assert_any_call({"canonical_uid": "known_user"})
