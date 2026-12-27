import tests  # noqa: F401  isort: skip

import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from tests.phase6a_test_support import isolated_configure_save

from app.factory import create_app
from app.routes.ui import (
    ANIME_GENRES,
    _render,
    check_gemini_api_key_valid,
    handle_configure_form,
    sync_user_profiles_task,
    ui_bp,
)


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


if __name__ == "__main__":
    unittest.main()
