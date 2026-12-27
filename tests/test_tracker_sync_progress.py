import tests  # noqa: F401  isort: skip

import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from tests.phase6a_test_support import isolated_configure_save

from app.factory import create_app
from app.routes.manifest.builder import build_user_manifest
from app.routes.ui.config_form import handle_configure_form
from app.services.anilist_service import UpdateStatus


class TestTrackerSyncProgress(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.app = create_app()
        for target in (
            "app.routes.subtitles.claim_scrobble",
            "app.services.db.update_user_fields",
            "app.services.db.update_user_watchlist_cache_progress",
        ):
            mock = patch(target, return_value="owner")
            mock.start()
            self.addCleanup(mock.stop)

    async def test_configure_form_saves_sync_progress_flags(self):
        user = {
            "uid": "u1",
            "mal_sync_progress": True,
            "anilist_sync_progress": True,
            "simkl_sync_progress": True,
        }
        form = {
            "mal_sync_progress": "false",
            "anilist_sync_progress": "false",
            "simkl_sync_progress": "true",
        }
        with isolated_configure_save(user):
            await handle_configure_form(user, form)
        self.assertFalse(user["mal_sync_progress"])
        self.assertFalse(user["anilist_sync_progress"])
        self.assertTrue(user["simkl_sync_progress"])

    async def test_configure_form_omitted_flags_preserve_existing(self):
        user = {
            "uid": "u1",
            "mal_sync_progress": False,
            "anilist_sync_progress": True,
        }
        form = {
            "simkl_sync_progress": "false",
        }
        with isolated_configure_save(user):
            await handle_configure_form(user, form)
        self.assertFalse(user["mal_sync_progress"])
        self.assertTrue(user["anilist_sync_progress"])
        self.assertFalse(user["simkl_sync_progress"])

    async def test_subtitles_all_sync_disabled_early_exit_no_resolvers(self):
        user = {
            "uid": "u_nosync",
            "manifest_token": "tok_nosync",
            "tracking_events_enabled": False,
            "mal_access_token": "tok_mal",
            "mal_enabled": True,
            "mal_sync_progress": False,
            "anilist_token": "tok_al",
            "anilist_enabled": True,
            "anilist_sync_progress": False,
            "simkl_access_token": "tok_simkl",
            "simkl_enabled": True,
            "simkl_sync_progress": False,
        }
        with (
            patch("app.routes.install_access.lookup_user_key", return_value=(user, "token")),
            patch("app.routes.subtitles.release_scrobble") as release,
            patch("app.lib.id_resolver.resolve_mal_to_kitsu", AsyncMock()) as mock_mal_resolver,
            patch("app.services.progress_sync.sync_mal", AsyncMock()) as mock_sync_mal,
            patch("app.services.progress_sync.sync_anilist", AsyncMock()) as mock_sync_al,
        ):
            async with self.app.test_client() as tc:
                resp = await tc.get("/tok_nosync/subtitles/series/mal:1234:2.json")
            self.assertEqual(resp.status_code, 200)
            data = await resp.get_json()
            self.assertEqual(data, {"subtitles": []})
            # Resolver must NEVER be called when all sync is disabled
            mock_mal_resolver.assert_not_called()
            mock_sync_mal.assert_not_called()
            mock_sync_al.assert_not_called()
            # Debounce key must be cleared on early exit
            release.assert_called_once_with("u_nosync", "mal:1234:2", 2, "owner")

    async def test_subtitles_selective_sync_anilist_off_mal_on(self):
        user = {
            "uid": "u_selective",
            "manifest_token": "tok_selective",
            "tracking_events_enabled": False,
            "mal_access_token": "tok_mal",
            "mal_enabled": True,
            "mal_sync_progress": True,
            "anilist_token": "tok_al",
            "anilist_enabled": True,
            "anilist_sync_progress": False,
        }
        with (
            patch("app.routes.install_access.lookup_user_key", return_value=(user, "token")),
            patch("app.lib.id_resolver.resolve_mal_to_kitsu", AsyncMock(return_value="7442")),
            patch("app.services.progress_sync.resolve", AsyncMock(return_value=("16498", "16498"))),
            patch("app.services.db.get_cached_ids", return_value=None),
            patch("app.services.db.cache_ids"),
            patch("app.services.progress_sync.sync_mal", AsyncMock(return_value=UpdateStatus.OK)) as mock_sync_mal,
            patch("app.services.progress_sync.sync_anilist", AsyncMock(return_value=UpdateStatus.OK)) as mock_sync_al,
        ):
            async with self.app.test_client() as tc:
                resp = await tc.get("/tok_selective/subtitles/series/mal:16498:3.json")
            self.assertEqual(resp.status_code, 200)
            mock_sync_mal.assert_awaited_once()
            mock_sync_al.assert_not_called()

    async def test_subtitles_master_disabled_prevents_sync_even_if_flag_true(self):
        user = {
            "uid": "u_master_off",
            "manifest_token": "tok_master_off",
            "tracking_events_enabled": False,
            "anilist_token": "tok_al",
            "anilist_enabled": False,
            "anilist_sync_progress": True,
        }
        with (
            patch("app.routes.install_access.lookup_user_key", return_value=(user, "token")),
            patch("app.lib.id_resolver.resolve_anilist_to_kitsu", AsyncMock()) as mock_al_resolver,
            patch("app.services.progress_sync.sync_anilist", AsyncMock()) as mock_sync_al,
        ):
            async with self.app.test_client() as tc:
                resp = await tc.get("/tok_master_off/subtitles/series/anilist:16498:1.json")
            self.assertEqual(resp.status_code, 200)
            mock_al_resolver.assert_not_called()
            mock_sync_al.assert_not_called()

    async def test_subtitles_default_backwards_compatible(self):
        # User without explicit *_sync_progress fields defaults to syncing
        user = {
            "uid": "u_legacy",
            "manifest_token": "tok_legacy",
            "tracking_events_enabled": False,
            "anilist_token": "tok_al",
            "anilist_enabled": True,
        }
        with (
            patch("app.routes.install_access.lookup_user_key", return_value=(user, "token")),
            patch("app.lib.id_resolver.resolve_anilist_to_kitsu", AsyncMock(return_value="7442")),
            patch("app.services.progress_sync.resolve", AsyncMock(return_value=("16498", "16498"))),
            patch("app.services.db.get_cached_ids", return_value=None),
            patch("app.services.db.cache_ids"),
            patch("app.services.progress_sync.sync_anilist", AsyncMock(return_value=UpdateStatus.OK)) as mock_sync_al,
        ):
            async with self.app.test_client() as tc:
                resp = await tc.get("/tok_legacy/subtitles/series/anilist:16498:1.json")
            self.assertEqual(resp.status_code, 200)
            mock_sync_al.assert_awaited_once()

    def test_manifest_preserves_catalogues_when_sync_progress_is_false(self):
        user = {
            "uid": "u_cat",
            "manifest_token": "tok_cat",
            "anilist_token": "tok_al",
            "anilist_enabled": True,
            "anilist_sync_progress": False,
            "enable_catalogs": True,
        }
        manifest = build_user_manifest("u_cat", user)
        al_catalogs = [c["id"] for c in manifest.get("catalogs", []) if c["id"].startswith("anilist_")]
        self.assertGreater(len(al_catalogs), 0)
        self.assertIn("anilist_watching", al_catalogs)


if __name__ == "__main__":
    unittest.main()
