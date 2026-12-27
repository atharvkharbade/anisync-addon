import tests  # noqa: F401  isort: skip

import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from quart import Quart
from werkzeug.datastructures import MultiDict

from app.lib.catalog_defaults import DISCOVERY_CATALOG_IDS, new_episode_badge_enabled
from app.routes.manifest.catalogs import CATALOGS
from app.routes.ui import config_form
from tests.phase6a_test_support import isolated_configure_save


class TestConfigureFixes(unittest.IsolatedAsyncioTestCase):
    async def save(self, user, fields):
        user.update(uid="12345", manifest_token="install-token", allow_legacy_uid=False)
        app = Quart(__name__)
        async with app.test_request_context("/configure", headers={"Accept": "application/json"}):
            with isolated_configure_save(user):
                return await config_form.handle_configure_form(user, MultiDict(fields))

    async def test_marker_clears_one_list_without_touching_the_other(self):
        user = {"rec_excluded_movie_genres": ["Horror"], "rec_excluded_series_genres": ["Drama"]}
        await self.save(user, {"rec_excluded_movie_genres__present": "1"})
        self.assertEqual([], user["rec_excluded_movie_genres"])
        self.assertEqual(["Drama"], user["rec_excluded_series_genres"])
        await self.save(user, {"rec_excluded_series_genres": "Action"})
        self.assertEqual(["Action"], user["rec_excluded_series_genres"])

    async def test_changed_deepseek_key_without_validation_has_neutral_result(self):
        user = {"deepseek_api_key": "old", "deepseek_key_valid": True, "enable_ai_recommendations": False}
        result = await self.save(user, {"deepseek_api_key": "new"})
        self.assertFalse(user["deepseek_key_valid"])
        self.assertIsNone(result["deepseek_valid"])
        self.assertIsNone(result["fanart_valid"])

    async def test_warning_payload_includes_both_validation_results(self):
        user = {"enable_ai_recommendations": True, "meta_backdrop_provider": "fanarttv"}
        with (
            patch("app.routes.ui.validation.check_deepseek_api_key_valid", AsyncMock(return_value=(True, ""))),
            patch("app.routes.ui.validation.check_fanart_api_key_valid", AsyncMock(return_value=(False, ""))),
        ):
            result = await self.save(user, {"deepseek_api_key": "new-deepseek", "fanart_personal_key": "new-fanart"})
        self.assertEqual("warning", result["status"])
        self.assertIs(True, result["deepseek_valid"])
        self.assertIs(False, result["fanart_valid"])

    def test_default_discovery_order(self):
        from app.lib.starter_lineups import CATALOG_EDITOR_ROWS
        row_ids = [row[0] for row in CATALOG_EDITOR_ROWS]
        offsets = [row_ids.index(catalog_id) for catalog_id in DISCOVERY_CATALOG_IDS]
        self.assertEqual(offsets, sorted(offsets))
        self.assertEqual(DISCOVERY_CATALOG_IDS, tuple(config_form.POSSIBLE_CATS[-len(offsets):]))
        self.assertEqual(DISCOVERY_CATALOG_IDS, tuple(c["id"] for c in CATALOGS if c["id"] in DISCOVERY_CATALOG_IDS))

    def test_badge_fallback_preserves_explicit_false(self):
        self.assertTrue(new_episode_badge_enabled({}))
        self.assertFalse(new_episode_badge_enabled({"sort_by_new_episodes": False}))
        self.assertFalse(new_episode_badge_enabled({"enable_new_episodes_badge": False, "sort_by_new_episodes": True}))
