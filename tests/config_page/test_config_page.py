import tests  # noqa: F401  isort: skip

import datetime
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import mongomock
from jinja2 import Environment, FileSystemLoader
from markupsafe import escape

from app.factory import create_app
from app.routes.ui import (
    ANIME_GENRES,
    _render,
    check_gemini_api_key_valid,
    handle_configure_form,
    sync_user_profiles_task,
    ui_bp,
)
from app.services.credits import CREDIT_GROUPS, PROJECT_LINKS
from tests.support.config_page import isolated_configure_save


class TestUISubpackage(unittest.IsolatedAsyncioTestCase):
    def test_reexports(self):
        """Verify key symbols are available on app.routes.ui."""
        self.assertIsNotNone(ui_bp)
        self.assertIsInstance(ANIME_GENRES, list)
        self.assertTrue(callable(_render))
        self.assertTrue(callable(sync_user_profiles_task))
        self.assertTrue(callable(check_gemini_api_key_valid))
        self.assertTrue(callable(handle_configure_form))

    def test_registered_routes(self):
        """Verify all endpoints are registered on the application via ui_bp."""
        app = create_app()
        expected_endpoints = [
            "ui.index",
            "ui.guest_login",
            "ui.configure",
            "ui.delete_account",
            "ui.validate_gemini_key",
            "ui.validate_deepseek_key",
            "ui.validate_fanart_key",
            "ui.validate_rpdb_key",
            "ui.validate_top_poster_key",
            "ui.health",
        ]
        for ep in expected_endpoints:
            self.assertIn(ep, app.view_functions, f"Expected endpoint {ep} not found in app.view_functions")

    async def test_check_gemini_empty_key(self):
        valid, msg = await check_gemini_api_key_valid("")
        self.assertFalse(valid)
        self.assertEqual(msg, "Key cannot be empty")

    @patch("httpx.AsyncClient.post")
    async def test_check_gemini_success(self, mock_post):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_post.return_value = mock_resp

        valid, msg = await check_gemini_api_key_valid("test_key")
        self.assertTrue(valid)
        self.assertEqual(msg, "API key verified")
        self.assertEqual(mock_post.call_count, 1)

    @patch("httpx.AsyncClient.post")
    async def test_check_gemini_invalid_key_early_exit(self, mock_post):
        mock_resp = MagicMock()
        mock_resp.status_code = 400
        mock_resp.json.return_value = {
            "error": {
                "message": "API key not valid. Please pass a valid API key.",
                "details": [{"reason": "API_KEY_INVALID"}],
            }
        }
        mock_post.return_value = mock_resp

        valid, msg = await check_gemini_api_key_valid("bad_key")
        self.assertFalse(valid)
        self.assertIn("API key not valid", msg)
        # Verify it early exited after 1 attempt rather than testing all fallback models
        self.assertEqual(mock_post.call_count, 1)

    @patch("httpx.AsyncClient.post")
    async def test_check_gemini_fallback_on_first_model_error(self, mock_post):
        fail_resp = MagicMock()
        fail_resp.status_code = 503
        fail_resp.json.return_value = {"error": {"message": "Service Unavailable"}}

        success_resp = MagicMock()
        success_resp.status_code = 200

        mock_post.side_effect = [fail_resp, success_resp]

        valid, msg = await check_gemini_api_key_valid("valid_key")
        self.assertTrue(valid)
        self.assertEqual(msg, "API key verified")
        self.assertEqual(mock_post.call_count, 2)

    async def test_handle_configure_form(self):
        user = {"uid": "test_uid", "catalogs": []}
        form = {
            "mal_enabled": "true",
            "combine_watchlists": "true",
            "sorted_catalogs": "mal_watching,comb_watching",
            "cat_mal_watching": "on",
            "cat_comb_watching": "on",
        }
        with isolated_configure_save(user) as saved:
            await handle_configure_form(user, form)
        self.assertTrue(user["mal_enabled"])
        self.assertTrue(user["combine_watchlists"])
        self.assertIn("mal_watching", user["catalogs"])
        self.assertIn("comb_watching", user["catalogs"])
        self.assertEqual(len(saved.writes), 1)

    @patch("app.routes.ui.validation.check_fanart_api_key_valid", AsyncMock(return_value=(True, "API key verified ✓")))
    @patch("app.routes.ui.validation.check_deepseek_api_key_valid", AsyncMock(return_value=(True, "API key verified ✓")))
    async def test_handle_configure_form_fanart_and_deepseek(self):
        user = {"uid": "test_uid", "catalogs": [], "enable_recommendations": True}
        form = {
            "meta_backdrop_provider": "fanarttv",
            "fanart_personal_key": "0123456789abcdef0123456789abcdef",
            "enable_ai_recommendations": "on",
            "ai_provider": "deepseek",
            "deepseek_api_key": "sk-test-deepseek-key",
        }
        with isolated_configure_save(user) as saved:
            await handle_configure_form(user, form)
        self.assertEqual(user["fanart_personal_key"], "0123456789abcdef0123456789abcdef")
        self.assertTrue(user["fanart_key_valid"])
        self.assertEqual(user["deepseek_api_key"], "sk-test-deepseek-key")
        self.assertTrue(user["deepseek_key_valid"])
        self.assertEqual(len(saved.writes), 1)


class AboutPageTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch("app.services.db.db", mongomock.MongoClient().db))
        self.app = create_app()

    async def test_about_lists_project_links_and_every_credit(self):
        resp = await self.app.test_client().get("/about")
        self.assertEqual(resp.status_code, 200)
        html = await resp.get_data(as_text=True)
        self.assertIn('id="credits"', html)
        for link in PROJECT_LINKS:
            self.assertIn(link["url"], html)
        for group in CREDIT_GROUPS:
            for item in group["items"]:
                self.assertIn(str(escape(item["name"])), html, item["name"])
        # Notices the providers' terms ask for
        self.assertIn("This product uses the TMDB API but is not endorsed or certified by TMDB.", html)
        self.assertIn("Metadata provided by TheTVDB.", html)
        self.assertIn("https://thetvdb.com/subscribe", html)

    async def test_credits_redirects_to_the_credits_section(self):
        resp = await self.app.test_client().get("/credits")
        self.assertEqual(resp.status_code, 301)
        self.assertEqual(resp.headers["Location"], "/about#credits")


class TestUiCopyAndConfirmMarkup(unittest.TestCase):
    def test_sync_help_line_and_no_window_confirm(self):
        root = Path(__file__).resolve().parents[2]
        env = Environment(loader=FileSystemLoader(str(root / "templates")))
        env.globals["static_asset"] = lambda p: f"/static/{p}"
        env.globals["url_for"] = lambda name, **kw: f"/{name}"
        env.globals["session"] = {}
        tmpl = env.get_template("playback_accounts.html")
        for provider, label in (("stremio", "Stremio"), ("nuvio", "Nuvio")):
            html = tmpl.module.watched_controls(provider, {"watched_sync_enabled": False, "resume_sync_enabled": False, "expired": False})
            self.assertIn(f"When you turn this on, your tracker history is marked in {label} once, then new episodes are marked as you watch them.", html)
            skipped_html = tmpl.module.watched_controls(
                provider,
                {
                    "watched_synced_at": datetime.datetime.now(datetime.UTC),
                    "watched_sync_status": "partial",
                    "watched_sync_counts": {"titles": 0, "written": 0, "skipped_foreign": 0, "skipped_conflicts": 2},
                    "watched_sync_items": {"checked": [], "updated": [], "skipped": [{"id": "c1", "title": "Beastars", "detail": "Trackers disagree"}]},
                },
            )
            self.assertIn('id="' + provider + '-stat-skipped">2<', skipped_html)

        nav_js = (root / "app" / "static" / "js" / "configure" / "nav.js").read_text(encoding="utf-8")
        playback_html = (root / "templates" / "playback_accounts.html").read_text(encoding="utf-8")
        base_html = (root / "templates" / "base.html").read_text(encoding="utf-8")
        self.assertNotIn("window.confirm(", nav_js)
        self.assertNotIn("window.confirm(", playback_html)
        self.assertIn("id=\"asConfirmModal\"", base_html)
        self.assertIn("window.asConfirm =", base_html)
