import tests  # noqa: F401  isort: skip

import unittest
from contextlib import nullcontext
from datetime import UTC, datetime
from unittest.mock import MagicMock, patch

from quart.sessions import SecureCookieSessionInterface

from app.factory import create_app
from app.routes.auth import helpers, playback
from app.routes.auth.access import CONFIGURE_STARTER, PROOF
from app.routes.ui import routes


class TestStarterEligibility(unittest.IsolatedAsyncioTestCase):
    def test_new_tracker_account_marks_the_browser_once(self):
        users = MagicMock()
        users.find.return_value.limit.return_value = []
        users.find_one.return_value = None
        browser = {}

        with (
            patch.object(helpers.db, "get_collection", return_value=users),
            patch.object(helpers, "account_lock", side_effect=lambda _: nullcontext()),
            patch.object(helpers, "save_tracker_connection", return_value=True),
            patch.object(helpers, "remember_tracker_authority"),
        ):
            with helpers.resolve_or_create_user(browser, {"intent": "signin", "target_uid": None}, "mal", "27") as (uid, user):
                user["mal_access_token"] = "fixture"
        self.assertTrue(browser["is_new_user"])
        self.assertEqual(browser[CONFIGURE_STARTER], uid)

    def test_new_playback_account_gets_setup_but_returning_one_does_not(self):
        browser = {CONFIGURE_STARTER: "other-uid"}
        with patch.object(playback, "session", browser):
            playback.finish_signin("stremio", "fixture", "some-uid", created=True, enabled=True)
        self.assertTrue(browser["is_new_user"])
        self.assertEqual(browser[CONFIGURE_STARTER], "some-uid")
        browser = {CONFIGURE_STARTER: "some-uid"}
        with patch.object(playback, "session", browser):
            playback.finish_signin("stremio", "fixture", "some-uid", created=False, enabled=True)
        self.assertNotIn(CONFIGURE_STARTER, browser)

    async def test_settings_consumes_tracker_eligibility_after_one_render(self):
        app = create_app()
        app.session_interface = SecureCookieSessionInterface()
        app.config["SESSION_COOKIE_SECURE"] = False
        user = {
            "uid": "fixture",
            "manifest_token": "fixture-token",
            "mal_access_token": "fixture",
            "last_profile_sync": datetime.now(UTC).replace(tzinfo=None),
        }
        client = app.test_client()
        async with client.session_transaction() as browser:
            browser["user"] = {"uid": user["uid"]}
            browser[PROOF] = {"uid": user["uid"], "provider": "mal", "identity": "27"}
            browser[CONFIGURE_STARTER] = user["uid"]

        with (
            patch.object(routes, "get_user", return_value=user),
            patch("app.routes.ui.blueprint.get_user", return_value=user),
            patch.object(routes, "can_edit_settings", return_value=True),
            patch.object(routes, "owns_account", return_value=True),
            patch.object(routes, "get_kitsu_grant", return_value=None),
            patch.object(routes, "grants", return_value=MagicMock(find_one=MagicMock(return_value=None))),
        ):
            first = await client.get("/configure")
            second = await client.get("/configure")
        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200)
        first_html = await first.get_data(as_text=True)
        second_html = await second.get_data(as_text=True)
        self.assertIn('id="configure-setup"', first_html)
        self.assertIn('data-first-run="true"', first_html)
        self.assertNotIn('data-first-run="true"', second_html)
        self.assertIn('id="run-setup-again"', second_html)
        self.assertNotIn('id="configure-starter"', first_html)
