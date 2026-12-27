"""Issue #30: per-tracker 'Sync Watch Progress' switches gate write-back only."""

import tests  # noqa: F401  isort: skip

import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import app.routes.subtitles as subs
from tests.phase6a_test_support import isolated_configure_save

from app.services import progress_sync


def _user(**kw):
    u = {
        "uid": "u1",
        "tracking_events_enabled": False,
        "mal_access_token": "m",
        "anilist_token": "a",
        "simkl_access_token": "s",
    }
    u.update(kw)
    return u


class TestSubtitlesSyncToggle(unittest.IsolatedAsyncioTestCase):
    async def _play(self, user, content_id="kitsu:244:5", cached_ids=None):
        mocks = {
            "mal": AsyncMock(return_value=None),
            "al": AsyncMock(return_value=None),
            "simkl": AsyncMock(return_value=None),
            "resolve": AsyncMock(return_value=("269", "269")),
            "mal2kitsu": AsyncMock(return_value="244"),
            "release": MagicMock(),
        }

        async def respond(data, **kw):
            return data

        with patch("app.routes.install_access.lookup_user_key", return_value=(user, "token")), patch.object(subs, "is_valid_user_id", return_value=True), \
             patch.object(progress_sync, "sync_mal", mocks["mal"]), patch.object(progress_sync, "sync_anilist", mocks["al"]), \
             patch.object(progress_sync, "sync_simkl", mocks["simkl"]), patch.object(progress_sync, "resolve", mocks["resolve"]), \
             patch.object(subs, "claim_scrobble", return_value="owner"), \
             patch.object(subs, "release_scrobble", mocks["release"]), \
             patch("app.services.db.update_user_fields"), \
             patch.object(subs, "respond_with", side_effect=respond), \
             patch("app.lib.id_resolver.resolve_mal_to_kitsu", mocks["mal2kitsu"]), \
             patch("app.lib.id_resolver.resolve_simkl_to_kitsu", AsyncMock(return_value="244")), \
             patch("app.services.db.get_cached_ids", return_value=cached_ids), \
             patch("app.services.db.update_user_watchlist_cache_progress"), \
             patch("app.routes.meta.fetch_anizp_metadata", AsyncMock(return_value={})):
            fn = getattr(subs.handle_subtitles, "__wrapped__", subs.handle_subtitles)
            await fn("u1", "series", content_id)
        return mocks

    async def test_defaults_sync_all_trackers(self):
        m = await self._play(_user(), cached_ids={"simkl_id": "41066"})
        m["mal"].assert_called_once()
        m["al"].assert_called_once()
        m["simkl"].assert_called_once()

    async def test_anilist_sync_off_only_skips_anilist(self):
        m = await self._play(_user(anilist_sync_progress=False), cached_ids={"simkl_id": "41066"})
        m["mal"].assert_called_once()
        m["al"].assert_not_called()
        m["simkl"].assert_called_once()

    async def test_all_sync_off_skips_resolution_and_clears_debounce(self):
        user = _user(mal_sync_progress=False, anilist_sync_progress=False, simkl_sync_progress=False)
        m = await self._play(user, content_id="mal:269:5")
        m["mal2kitsu"].assert_not_called()
        m["resolve"].assert_not_called()
        for k in ("mal", "al", "simkl"):
            m[k].assert_not_called()
        m["release"].assert_called_once_with("u1", "mal:269:5", 5, "owner")

    async def test_disabled_tracker_never_syncs_even_with_sync_on(self):
        m = await self._play(_user(anilist_enabled=False, anilist_sync_progress=True), cached_ids={"simkl_id": "41066"})
        m["al"].assert_not_called()
        m["mal"].assert_called_once()

    async def test_simkl_prefix_id_is_not_overwritten_by_cache(self):
        m = await self._play(_user(mal_sync_progress=False, anilist_sync_progress=False), content_id="simkl:999999:5", cached_ids={"simkl_id": None})
        m["simkl"].assert_called_once()
        self.assertEqual(m["simkl"].call_args.kwargs.get("simkl_id"), "999999")


class TestConfigFormSyncToggle(unittest.IsolatedAsyncioTestCase):
    async def test_form_saves_and_omitted_keeps_value(self):
        from app.routes.ui.config_form import handle_configure_form

        user = {"uid": "u1", "anilist_sync_progress": False, "mal_sync_progress": True}
        with isolated_configure_save(user):
            await handle_configure_form(user, {"mal_sync_progress": "false", "simkl_sync_progress": "true"})
        self.assertFalse(user["mal_sync_progress"])
        self.assertTrue(user["simkl_sync_progress"])
        self.assertFalse(user["anilist_sync_progress"])


class TestManifestKeepsCatalogsWithSyncOff(unittest.TestCase):
    def test_anilist_catalogs_still_listed(self):
        import inspect

        import app.routes.manifest.catalogs as cats

        src = inspect.getsource(cats)
        self.assertNotIn("sync_progress", src)


if __name__ == "__main__":
    unittest.main()
