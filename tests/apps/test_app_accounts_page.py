import tests  # noqa: F401  isort: skip

import unittest

from quart import render_template

from app.factory import create_app
from config import Config


class PlaybackUI(unittest.IsolatedAsyncioTestCase):
    async def test_landing_and_guest_have_both_providers(self):
        app = create_app()
        landing = await app.test_client().get("/")
        text = await landing.get_data(as_text=True)
        self.assertIn("Sign in with Stremio", text)
        self.assertIn("Sign in with Nuvio", text)
        async with app.test_request_context("/configure"):
            rendered = await render_template(
                "playback_accounts.html", playback_guest=True, playback_grants={},
                nuvio_config={"base": Config.NUVIO_BASE_URL, "key": Config.NUVIO_PUBLISHABLE_KEY},
            )
        self.assertIn("Sign in with Stremio or Nuvio to get recommendations", rendered)
        self.assertIn("Your password goes directly to Nuvio", rendered)
        self.assertIn('/auth/v1/token?grant_type=password', rendered)
        self.assertIn("id: 'default', profile_index: 1", rendered)
        self.assertNotIn('name="password"', rendered)

    async def test_manifest_session_cannot_manage_login_and_switch_is_opt_out(self):
        app = create_app()
        async with app.test_request_context("/configure"):
            html = await render_template(
                "playback_accounts.html", playback_grants={"stremio": {
                    "profile_name": "<Kids>", "login_enabled": True, "expired": True, "push_enabled": False,
                }},
                playback_owner=False,
            )
        self.assertIn("Reconnect required", html)
        self.assertIn("&lt;Kids&gt;", html)
        self.assertIn("Sign out and sign in", html)
        self.assertNotIn('id="stremio-disconnect"', html)
        self.assertNotIn('id="stremio-push" checked', html)

    async def test_media_popup_triggers_and_kitsu_actions_follow_account_mode(self):
        app = create_app()
        async with app.test_request_context("/configure"):
            for guest in (True, False):
                with self.subTest(guest=guest):
                    context = {
                        "user": {"is_guest": guest}, "playback_guest": guest,
                        "playback_owner": not guest, "playback_split": True,
                        "nuvio_config": {"base": "https://nuvio.test", "key": "public"},
                    }
                    trackers = await render_template("configure/_accounts.html", **context)
                    kitsu = await render_template("kitsu_dialog.html", **context)
                    media = await render_template("playback_accounts.html", **context)
                    self.assertIn('data-provider="kitsu"', trackers)
                    self.assertIn('data-bs-target="#kitsuLoginModal"', trackers)
                    endpoint = "/signin-kitsu" if guest else "/connect-kitsu"
                    self.assertIn(f'action="{endpoint}"', kitsu)
                    for provider in ("stremio", "nuvio"):
                        self.assertIn(f'data-bs-target="#{provider}PlaybackModal"', media)
                        self.assertIn(f'id="{provider}PlaybackModal"', media)
                        self.assertIn(f'id="{provider}-profile-picker" hidden disabled', media)

    async def test_settings_reentry_keeps_provider_popup_triggers(self):
        app = create_app()
        async with app.test_request_context("/configure"):
            html = await render_template(
                "configure_signin.html", tracker_methods=[], kitsu_signin_available=True,
                playback_providers=[("stremio", "Stremio")], playback_grants={},
                playback_entry=True, playback_signin_intent="settings",
            )
        self.assertIn('data-bs-target="#kitsuLoginModal"', html)
        self.assertIn('name="intent" value="settings"', html)
        self.assertIn('data-bs-target="#stremioPlaybackModal"', html)
        self.assertNotIn('id="stremio-web-login-btn"', html)
        self.assertNotIn('data-bs-target="#nuvioPlaybackModal"', html)

    async def test_privacy_html_and_json_describe_providers(self):
        app = create_app()
        client = app.test_client()
        for path in ("/privacy", "/privacy.json"):
            response = await client.get(path)
            body = await response.get_data(as_text=True)
            for phrase in ("Stremio", "Nuvio", "refresh token", "six hours", "five minutes"):
                self.assertIn(phrase, body)
