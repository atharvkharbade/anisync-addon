import tests  # noqa: F401  isort: skip

import json
import secrets
import unittest
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch

from quart import Quart
from werkzeug.datastructures import MultiDict

from app.lib.catalog_defaults import DISCOVERY_CATALOG_IDS, new_episode_badge_enabled
from app.routes.auth.helpers import save_tracker_connection
from app.routes.manifest.catalogs import CATALOGS
from app.routes.ui import config_form
from app.services.db import users
from app.services.db.connection import users_collection
from tests.support.config_page import MemoryUsers, isolated_configure_save


class TestConfigSaving(unittest.IsolatedAsyncioTestCase):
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


class TestConfigureSaveProtection(unittest.IsolatedAsyncioTestCase):
    async def test_save_preserves_last_sync_and_both_lease_fields(self):
        from app.routes.ui.config_form import handle_configure_form

        user = {"uid": "canonical_user", "last_sync": {}, "mal_refresh_lock_owner": "old"}
        latest = {
            "last_sync": {"mal": {"status": "ok", "episode": 5}},
            "mal_refresh_lock_until": 100,
            "mal_refresh_lock_owner": "new",
        }
        with isolated_configure_save(user) as collection:
            collection.document.update(latest)
            await handle_configure_form(user, {"hide_nsfw": "false"})
        for field, value in latest.items():
            self.assertNotIn(field, collection.writes[0][1]["$set"])
            self.assertEqual(user[field], value)


def _now():
    return datetime.now(UTC).replace(tzinfo=None)


class _TempUser:
    def __init__(self, **fields):
        self.uid = "zz_review_" + secrets.token_hex(6)
        self.doc = {"uid": self.uid, "manifest_token": secrets.token_urlsafe(16), **fields}

    def __enter__(self):
        users_collection.insert_one(dict(self.doc))
        return self

    def __exit__(self, *exc):
        users_collection.delete_many({"uid": self.uid})

    def get(self):
        return users_collection.find_one({"uid": self.uid})


def _near_expiry_mal(**extra):
    return {
        "mal_access_token": "old_access",
        "mal_refresh_token": "old_refresh",
        "mal_expires_at": _now() + timedelta(minutes=30),
        "mal_enabled": True,
        **extra,
    }


class TestSettingsSaveKeepsTokenState(unittest.IsolatedAsyncioTestCase):
    async def test_save_keeps_token_rotated_mid_request(self):
        from app.routes.ui.config_form import handle_configure_form

        with _TempUser(**_near_expiry_mal(mal_token_expired=True)) as u:
            stale = u.get()  # what the form loaded at request start
            users_collection.update_one(
                {"uid": u.uid},
                {"$set": {"mal_access_token": "rotated_access", "mal_refresh_token": "rotated_refresh"},
                 "$unset": {"mal_token_expired": ""}},
            )
            await handle_configure_form(stale, {"hide_nsfw": "false"})
            self.assertEqual(stale["mal_refresh_token"], "rotated_refresh")
            self.assertEqual(stale["mal_access_token"], "rotated_access")
            self.assertNotIn("mal_token_expired", stale)
            self.assertFalse(stale["hide_nsfw"])


class TestProfileSyncAndSaveRace(unittest.IsolatedAsyncioTestCase):
    async def test_profile_sync_writes_only_profile_fields(self):
        from app.routes.ui.profile_sync import sync_user_profiles_task

        with _TempUser(anilist_token="al_tok", anilist_enabled=True, anilist_id="111",
                       hide_nsfw=True, mal_refresh_token="keep_me") as u:
            stale_view = u.get()
            # something else changes the doc while the sync's API call is in flight
            async def viewer(_tok):
                users_collection.update_one({"uid": u.uid}, {"$set": {"hide_nsfw": False, "mal_refresh_token": "rotated"}})
                return {"name": "NewName", "avatar": {"large": "http://img/new.png"}}

            with patch("app.api.anilist.get_viewer", AsyncMock(side_effect=viewer)):
                await sync_user_profiles_task(u.uid)
            doc = u.get()
            self.assertEqual(doc["anilist_username"], "NewName")
            self.assertEqual(doc["anilist_picture"], "http://img/new.png")
            self.assertIn("last_profile_sync", doc)
            self.assertFalse(doc["hide_nsfw"], "profile sync must not roll back other settings")
            self.assertEqual(doc["mal_refresh_token"], "rotated")
            self.assertTrue(stale_view["hide_nsfw"])

    async def test_settings_save_keeps_profile_sync_and_anilist_id(self):
        from app.routes.ui.config_form import handle_configure_form

        with _TempUser(anilist_token="t", username="x") as u:
            stale = u.get()
            users_collection.update_one({"uid": u.uid}, {"$set": {
                "anilist_id": "222", "anilist_username": "Fresh", "picture": "http://p", "last_profile_sync": _now()}})
            await handle_configure_form(stale, {"title_language": "english"})
            self.assertEqual(stale["anilist_id"], "222")
            self.assertEqual(stale["anilist_username"], "Fresh")
            self.assertEqual(stale["picture"], "http://p")
            self.assertIn("last_profile_sync", stale)
            self.assertEqual(stale["title_language"], "english")


class TestCatalogDefaults(unittest.IsolatedAsyncioTestCase):
    def test_catalog_settings_revert_to_default_while_omitted_keep_saved(self):
        user = {
            "uid": "2000002",
            "anilist_token": "tok",
            "catalogs": ["anisync_trending", "mal_watching"],
            "catalogs_order": ["anisync_trending", "mal_watching"],
            "catalog_configs": {
                "anisync_trending": {
                    "placement": "discover_only",
                    "sort_by": "score",
                    "sort_order": "asc",
                    "poster_art": False,
                },
                "mal_watching": {
                    "placement": "discover_only",
                    "sort_by": "title",
                    "sort_order": "asc",
                    "poster_art": False,
                },
            },
        }
        # Posted {} for anisync_trending resets placement, sort_by, sort_order, poster_art;
        # mal_watching is omitted from posted and must retain its saved config.
        form = {
            "sorted_catalogs": "anisync_trending",
            "cat_anisync_trending": "on",
            "catalog_configs": json.dumps({"anisync_trending": {}}),
        }
        changes = config_form._catalog_form_changes(user, form, edit_kitsu=False)
        trending_cfg = changes["catalog_configs"]["anisync_trending"]
        self.assertNotIn("placement", trending_cfg)
        self.assertNotIn("sort_by", trending_cfg)
        self.assertNotIn("sort_order", trending_cfg)
        self.assertNotIn("poster_art", trending_cfg)
        self.assertEqual(
            changes["catalog_configs"]["mal_watching"],
            {"placement": "discover_only", "sort_by": "title", "sort_order": "asc", "poster_art": False},
        )

        # Explicit discover_only still saves cleanly
        form2 = {
            "sorted_catalogs": "anisync_trending",
            "cat_anisync_trending": "on",
            "catalog_configs": json.dumps({"anisync_trending": {"placement": "discover_only"}}),
        }
        changes2 = config_form._catalog_form_changes(user, form2, edit_kitsu=False)
        self.assertEqual(changes2["catalog_configs"]["anisync_trending"].get("placement"), "discover_only")


_nuvio_snapshot_patches = []


def setUpModule():
    # Nuvio sync tests run without the saved watched-history copy (it lives in the database).
    from unittest.mock import patch as _patch

    for target, new in (
        ("app.services.nuvio_watched_push._load_snapshot", lambda *_a, **_k: None),
        ("app.services.nuvio_watched_push._save_snapshot", lambda *_a, **_k: None),
    ):
        patcher = _patch(target, new)
        patcher.start()
        _nuvio_snapshot_patches.append(patcher)


def tearDownModule():
    while _nuvio_snapshot_patches:
        _nuvio_snapshot_patches.pop().stop()
