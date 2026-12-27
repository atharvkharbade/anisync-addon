import tests  # noqa: F401  isort: skip

import unittest
from copy import deepcopy
from unittest.mock import AsyncMock, patch

from quart import Quart

from app.routes.auth.helpers import save_tracker_connection
from app.routes.ui import config_form
from app.services.db import users
from tests.phase6a_test_support import MemoryUsers, isolated_configure_save


class TestAtomicConfigureSave(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.user = {
            "_id": "row", "uid": "12345", "manifest_token": "installed", "allow_legacy_uid": False,
            "mal_refresh_token": "old", "last_sync": {}, "deepseek_api_key": "secret",
            "deepseek_key_valid": True, "hide_nsfw": True,
        }

    async def test_refresh_survives_and_explicit_clear_unsets(self):
        with isolated_configure_save(self.user) as collection:
            def refresh(memory):
                memory.document.update(mal_refresh_token="rotated", last_sync={"mal": {"episode": 5}})

            collection.before_write = refresh
            await config_form.handle_configure_form(self.user, {
                "hide_nsfw": "false", "deepseek_api_key": "", "mal_refresh_token": "posted", "last_sync": "posted",
            })

        selector, update = collection.writes[0]
        self.assertEqual(selector["_id"], "row")
        self.assertEqual(update["$unset"], {"deepseek_api_key": ""})
        self.assertEqual(update["$set"], {"hide_nsfw": False, "deepseek_key_valid": False})
        self.assertEqual(self.user["mal_refresh_token"], "rotated")
        self.assertEqual(self.user["last_sync"], {"mal": {"episode": 5}})

    async def test_catalog_retry_keeps_concurrent_rows_and_config_keys(self):
        self.user.update(
            catalogs=["mal_watching"],
            catalogs_order=["mal_watching"],
            catalog_configs={"mal_watching": {"shape": "poster", "shuffle": False}},
        )
        with isolated_configure_save(self.user) as collection:
            def link_and_customize(memory):
                memory.document["catalogs"].append("kitsu_current")
                memory.document["catalogs_order"].append("kitsu_current")
                memory.document["catalog_configs"]["mal_watching"]["shuffle"] = True

            collection.before_write = link_and_customize
            await config_form.handle_configure_form(self.user, {
                "sorted_catalogs": "mal_watching", "cat_mal_watching": "on",
                "catalog_configs": '{"mal_watching":{"shape":"landscape","shuffle":false,"server":1},"bad.id":{"title":"bad"}}',
            })
        self.assertEqual(len(collection.writes), 2)
        self.assertEqual(self.user["catalogs"], ["mal_watching", "kitsu_current"])
        self.assertEqual(self.user["catalog_configs"], {"mal_watching": {"shape": "landscape", "shuffle": True}})

    async def test_expected_kitsu_link_and_legacy_token_reject_stale_writes(self):
        self.user.update(kitsu_link_id="old-link", kitsu_enabled=True, manifest_token="", allow_legacy_uid=True)
        with (
            isolated_configure_save(self.user) as collection,
            patch.object(config_form, "get_kitsu_grant", return_value={"_id": "grant"}),
            patch.object(config_form, "clear_user_events") as clear,
        ):
            collection.before_write = lambda memory: memory.document.update(
                kitsu_link_id="new-link", manifest_token="already-issued", allow_legacy_uid=False
            )
            response, status = await config_form.handle_configure_form(
                self.user, {"kitsu_enabled": "false", "kitsu_prefs_link_id": "old-link"}
            )
        self.assertEqual((response["status"], status), ("error", 409))
        self.assertTrue(collection.document["kitsu_enabled"])
        self.assertEqual(collection.document["manifest_token"], "already-issued")
        clear.assert_not_called()

    async def test_deleted_user_has_no_success_side_effects(self):
        app = Quart(__name__)
        app.secret_key = "test"
        with (
            isolated_configure_save(self.user) as collection,
            patch.object(config_form, "invalidate_user_watchlist_cache") as invalidate,
            patch.object(config_form, "clear_user_events", AsyncMock()) as clear,
        ):
            collection.before_write = lambda memory: setattr(memory, "document", None)
            async with app.test_request_context("/configure", headers={"Accept": "application/json"}):
                payload, status = await config_form.handle_configure_form(self.user, {"title_language": "romaji"})
        self.assertEqual(status, 401)
        self.assertEqual(payload["status"], "error")
        self.assertIsNone(collection.document)
        invalidate.assert_not_called()
        clear.assert_not_called()

    def test_disconnect_cannot_remove_a_reconnected_tracker_grant(self):
        original = deepcopy(self.user) | {"mal_access_token": "old-access"}
        updated = original.copy()
        updated.pop("mal_access_token")
        updated.pop("mal_refresh_token")
        collection = MemoryUsers(original)
        collection.before_write = lambda memory: memory.document.update(
            mal_access_token="new-access", mal_refresh_token="new-refresh"
        )
        with patch.object(users, "users_collection", collection):
            self.assertFalse(save_tracker_connection("mal", original, updated))
        self.assertEqual(collection.document["mal_refresh_token"], "new-refresh")
