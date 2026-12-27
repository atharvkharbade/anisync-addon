import tests  # noqa: F401  isort: skip

import unittest
from contextlib import nullcontext
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

from app.lib.addon_url import manifest_url
from app.routes.manifest.catalogs import recommendation_names
from app.services import nuvio_catalog_push as nu
from app.services import stremio_catalog_push as st

USER = {"uid": "fixture", "manifest_token": "sample", "enable_recommendations": True}
GRANT = {"_id": "fixture", "link_id": "link", "can_manage_addons": True, "auth_key": "fixture",
         "push_request": "job", "push_recommendations": True, "account_id": "a", "issuer": "test"}
OLD = [{"id": "anisync_item_1", "name": "Old"}]
NEW = [{"id": "anisync_item_1", "name": "New"}]


class RecommendationReinstallTests(unittest.IsolatedAsyncioTestCase):
    def test_compare_only_generated_names(self):
        rows = NEW + [{"id": "anisync_theme_1", "name": "School"}, {"id": "mal_watching", "name": "My row"}]
        self.assertEqual(recommendation_names(rows), {"anisync_item_1": "New", "anisync_theme_1": "School"})
        self.assertEqual(recommendation_names(rows), recommendation_names(list(reversed(rows))))

    async def test_changed_heading_reinstalls_despite_recent_install(self):
        grant = dict(GRANT, pushed_at=datetime.now(UTC))
        desired = {"id": st.MANIFEST["id"], "catalogs": NEW, "resources": ["catalog"]}
        own = {"manifest": dict(desired, catalogs=OLD), "transportUrl": manifest_url(USER)}
        other = {"manifest": {"id": "other"}}
        rows = [other, own]
        fresh = [other, dict(own, manifest=desired)]
        db = MagicMock()
        db.find_one.return_value = grant
        with (
            patch.object(st, "grants", return_value=db),
            patch.object(st, "exact_user", return_value=USER),
            patch.object(st, "filter_user_catalogs", return_value=NEW),
            patch.object(st, "build_user_manifest", return_value=desired),
            patch.object(st.stremio, "addon_collection_get", AsyncMock(side_effect=[
                (rows, 1), (rows, 1), ([other], 2), (fresh, 3),
            ])),
            patch.object(st.stremio, "addon_collection_set", AsyncMock()) as write,
        ):
            await st._run_claimed("fixture")
        self.assertEqual([c.args[1] for c in write.await_args_list], [[other], fresh])

    async def test_stremio_skips_missing_disabled_duplicate_or_unchanged(self):
        own = {"manifest": {"id": st.MANIFEST["id"], "catalogs": NEW}, "transportUrl": manifest_url(USER)}
        for rows in ([], [own, own], [own], [dict(own, enabled=False, manifest=dict(own["manifest"], catalogs=OLD))]):
            with (
                patch.object(st.stremio, "addon_collection_get", AsyncMock(return_value=(rows, 1))),
                patch.object(st.stremio, "addon_collection_set", AsyncMock()) as write,
            ):
                await st._push(GRANT, USER, NEW)
                write.assert_not_awaited()

    async def test_rebuild_does_not_bypass_cooldown_for_unrelated_changes(self):
        own = {"manifest": {"id": st.MANIFEST["id"], "catalogs": NEW}, "transportUrl": manifest_url(USER)}
        with patch.object(st.stremio, "addon_collection_get", AsyncMock(return_value=([own], 1))):
            result = await st._push(dict(GRANT, pushed_at=datetime.now(UTC)), USER, NEW + [{"id": "mal_watching"}])
        self.assertEqual(result, ("deferred", None))

    async def test_nuvio_changed_heading_only_reinstalls_one_enabled_owned_row(self):
        row = {"id": "installed", "url": manifest_url(USER), "enabled": True, "sort_order": 5}
        db = MagicMock()
        request = {"push_request": "job"}
        for rows, digest, shared, expected in [
            ([row], "old", False, "reinstalled"), ([row], "same", False, "unchanged"),
            ([], "old", False, "missing"), ([row, row], "old", False, "ambiguous"),
            ([dict(row, enabled=False)], "old", False, "inactive"),
            ([dict(row, url="https://other.invalid/manifest.json")], "old", False, "missing"),
            ([row], "old", True, "shared_profile"),
        ]:
            db.find_one.return_value = {"push_names": digest}
            with (
                self.subTest(expected=expected),
                patch.object(nu, "grants", return_value=db),
                patch.object(nu, "exact_user", return_value=USER),
                patch.object(nu, "claim_write_lease", return_value="lease"),
                patch.object(nu, "release_write_lease"),
                patch.object(nu, "account_lock", return_value=nullcontext()),
                patch.object(nu.nuvio, "profiles", AsyncMock()),
                patch.object(nu.nuvio_user_auth, "linked_profile", return_value=nu.nuvio.Profile("p", 2, "Test", shared, False)),
                patch.object(nu.nuvio, "addon_rows", AsyncMock(return_value=rows)),
                patch.object(nu, "_digest", return_value="same"),
                patch.object(nu, "reinstall", AsyncMock(return_value="reinstalled")) as install,
            ):
                self.assertEqual(await nu._refresh("access", GRANT, request), expected)
                self.assertEqual(install.await_count, int(expected == "reinstalled"))

    def test_only_publication_schedules_both_apps(self):
        with patch.object(st, "grants"), patch.object(nu, "schedule", return_value=True) as schedule, patch.object(st, "start_push") as start:
            st.request_push("fixture")
            schedule.assert_not_called()
            start.reset_mock()
            st.request_push("fixture", recommendations=True)
            schedule.assert_called_once_with("fixture")
            self.assertEqual(start.call_count, 2)
