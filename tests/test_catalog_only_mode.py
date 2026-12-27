"""Catalog only mode: AniSync serves catalogs and syncing, another addon serves show pages."""
import tests  # noqa: F401  isort: skip

import unittest
from unittest.mock import AsyncMock, Mock, patch

from app.api import stremio as stremio_api
from app.routes import install_access
from app.routes.catalog.watchlist.simkl import simkl_item_id
from app.routes.manifest.builder import build_user_manifest
from app.routes.manifest.catalogs import SHOW_PAGE_CATALOG_IDS
from app.routes.ui import config_form
from app.services import addon_order
from app.services import stremio_catalog_push as push_svc
from app.services.episode_skip import effective_skip_options, skip_options

USER = {"uid": "u1", "manifest_token": "tok1", "is_guest": False, "tracking_events_enabled": True}
GRANT = {"_id": "u1", "link_id": "l1", "auth_key": "k1", "can_manage_addons": True, "profile_name": "Master"}
# An addon whose meta resource covers AniSync's kitsu: shows (like AIOMetadata).
META_ADDON = {
    "transportUrl": "https://meta.test/manifest.json",
    "manifest": {"id": "meta.addon", "types": ["anime", "series"], "resources": ["catalog", "meta"], "idPrefixes": ["kitsu:", "mal:"]},
}


def _names(resources):
    return [item if isinstance(item, str) else item["name"] for item in resources]


class TestCatalogOnlyManifest(unittest.TestCase):
    def test_on_drops_meta_and_show_page_rows_but_keeps_syncing(self):
        manifest = build_user_manifest("u1", {**USER, "catalog_only": True}, schedule_recommendations=False)
        names = _names(manifest["resources"])
        self.assertNotIn("meta", names)
        self.assertEqual(names[:2], ["subtitles", "catalog"])
        self.assertIn("player", names)
        self.assertIn("library", names)
        self.assertFalse({c["id"] for c in manifest["catalogs"]} & SHOW_PAGE_CATALOG_IDS)
        # Subtitles and playback events still need AniSync's id prefixes.
        self.assertIn("kitsu", manifest["idPrefixes"])

    def test_off_is_unchanged(self):
        for user in (USER, {**USER, "catalog_only": False}):
            manifest = build_user_manifest("u1", user, schedule_recommendations=False)
            self.assertEqual(_names(manifest["resources"]), ["subtitles", "catalog", "meta", "player", "library"])
            self.assertTrue(SHOW_PAGE_CATALOG_IDS <= {c["id"] for c in manifest["catalogs"]})

    def test_guest_can_use_it(self):
        manifest = build_user_manifest("g1", {"is_guest": True, "catalog_only": True}, schedule_recommendations=False)
        self.assertEqual(_names(manifest["resources"]), ["subtitles", "catalog"])
        ids = {c["id"] for c in manifest["catalogs"]}
        self.assertIn("anisync_trending", ids)
        self.assertFalse(ids & SHOW_PAGE_CATALOG_IDS)

    def test_nothing_enabled_still_drops_show_page_rows(self):
        user = {**USER, "catalog_only": True, "enable_catalogs": False, "enable_search": False,
                "enable_recommendations": False, "enable_discovery_catalogs": False}
        self.assertEqual(build_user_manifest("u1", user, schedule_recommendations=False)["catalogs"], [])


class TestCatalogOnlyNotice(unittest.TestCase):
    def _manifest(self, user):
        return build_user_manifest("u1", user, schedule_recommendations=False)

    def test_notice_meta_is_scoped_to_the_notice(self):
        access = install_access.InstallAccess(user={**USER, "catalog_only": True}, old_domain=True)
        manifest = install_access.add_notices(self._manifest(access.user), access)
        metas = [r for r in manifest["resources"] if not isinstance(r, str) and r["name"] == "meta"]
        self.assertNotIn("meta", manifest["resources"])
        self.assertEqual(len(metas), 1)
        self.assertEqual(metas[0]["idPrefixes"], [install_access.NOTICE_ID_PREFIX])
        self.assertTrue(metas[0]["types"])

    def test_notice_without_catalog_only_is_unchanged(self):
        access = install_access.InstallAccess(user=USER, old_domain=True)
        manifest = install_access.add_notices(self._manifest(USER), access)
        self.assertEqual(manifest["resources"].count("meta"), 1)
        self.assertTrue(all(isinstance(r, str) or r["name"] != "meta" for r in manifest["resources"]))


class TestCatalogOnlySync(unittest.TestCase):
    def test_hide_switches_do_not_pause_watched_sync(self):
        user = {"skip_filler_episodes": True, "skip_recap_episodes": True}
        self.assertTrue(skip_options(user).any)
        self.assertTrue(effective_skip_options(user).any)
        self.assertFalse(effective_skip_options({**user, "catalog_only": True}).any)
        # Saved values are left alone.
        self.assertTrue(skip_options({**user, "catalog_only": True}).any)

    def test_saved_but_not_reinstalled_list_matches_push(self):
        """The old install still asks AniSync for meta; its episode list must use the push's switches."""
        import inspect

        import app.routes.meta as meta_routes
        import app.services.watched_push as push_mod
        source = inspect.getsource(meta_routes)
        self.assertIn("episode_skips = effective_skip_options(user)", source)
        self.assertNotIn("= skip_options(", source)
        self.assertNotIn("= skip_options(", inspect.getsource(push_mod))
        for catalog_only in (False, True):
            user = {"skip_filler_episodes": True, "catalog_only": catalog_only}
            # Meta list and push read the same switches either way.
            self.assertEqual(effective_skip_options(user).any, not catalog_only)

    def test_simkl_ids(self):
        self.assertEqual(simkl_item_id("1", "2", "3", "4", catalog_only=True), "kitsu:1")
        self.assertEqual(simkl_item_id(None, "2", "3", "4", catalog_only=True), "mal:2")
        self.assertEqual(simkl_item_id(None, None, "3", "4", catalog_only=True), "anilist:3")
        self.assertEqual(simkl_item_id(None, None, None, "4", catalog_only=True), "simkl:4")
        for mal, al in (("2", "3"), ("2", None), (None, "3"), (None, None)):
            self.assertEqual(simkl_item_id(None, mal, al, "4"), "simkl:4")
        self.assertEqual(simkl_item_id("1", "2", "3", "4"), "kitsu:1")


class TestCatalogOnlySettings(unittest.TestCase):
    def test_saved_and_pushed(self):
        self.assertIn("catalog_only", config_form._PREFERENCE_FIELDS)
        self.assertIn("catalog_only", config_form._MANIFEST_CATALOG_FIELDS)

    def test_first_save_after_upgrade_is_not_a_manifest_change(self):
        before = {"enable_catalogs": True}
        after = {"enable_catalogs": True, "catalog_only": False}
        self.assertEqual(config_form._manifest_signature(before), config_form._manifest_signature(after))
        self.assertNotEqual(config_form._manifest_signature(before), config_form._manifest_signature({**after, "catalog_only": True}))

    def test_ordinary_push_never_adds_meta(self):
        catalogs = build_user_manifest("u1", {**USER, "catalog_only": True}, schedule_recommendations=False)["catalogs"]
        self.assertIsNone(push_svc._ensure_show_page_resources({"resources": ["subtitles", "catalog"]}, catalogs))
        # An install from before the switch keeps its meta until the reinstall.
        self.assertIsNone(push_svc._ensure_show_page_resources({"resources": ["subtitles", "catalog", "meta"]}, catalogs))


class TestCatalogOnlyAddonOrder(unittest.IsolatedAsyncioTestCase):
    async def test_no_takeover_warning(self):
        result = await addon_order.status({**USER, "catalog_only": True}, {"_id": "u1"}, {"_id": "u1"})
        self.assertEqual(result, {"stremio": None, "nuvio": None})

    async def _fresh_install(self, user):
        grants_col = Mock()
        grants_col.find_one.return_value = {"_id": "u1"}
        with (
            patch.object(push_svc, "claim_write_lease", return_value="lease1"),
            patch.object(push_svc, "release_write_lease"),
            patch.object(push_svc, "exact_user", return_value=user),
            patch.object(push_svc, "grants", return_value=grants_col),
            patch.object(stremio_api, "addon_collection_get", AsyncMock(return_value=([META_ADDON], 10))),
            patch.object(stremio_api, "addon_collection_set", AsyncMock()) as setter,
        ):
            self.assertEqual(await push_svc.install_to_collection("u1", user, GRANT), "installed")
        return setter.await_args.args[1]

    async def test_fresh_install_goes_last(self):
        sent = await self._fresh_install({**USER, "catalog_only": True})
        self.assertEqual(sent[0], META_ADDON)
        self.assertNotIn("meta", _names(sent[1]["manifest"]["resources"]))

    async def test_fresh_install_without_it_goes_above_meta_addon(self):
        sent = await self._fresh_install(USER)
        self.assertEqual(sent[1], META_ADDON)


if __name__ == "__main__":
    unittest.main()
