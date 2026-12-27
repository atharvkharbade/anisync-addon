import tests  # noqa: F401  isort: skip

import copy
import unittest
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock, patch

from tests.phase6a_test_support import isolated_configure_save

from app.lib.meta_providers import get_effective_meta_providers
from app.routes.catalog.sorting.preferences import (
    get_catalog_sorting,
    is_catalog_shuffle_enabled,
)
from app.services.db import db
from app.services.db.legacy_settings_migration import (
    MIGRATION_ID,
    POSSIBLE_CATS,
    migrate_user_doc,
    run_legacy_settings_migration,
)
from app.services.db.users import get_user
from app.services.poster import get_poster_url


class TestLegacySettingsMigration(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.users_col = db.get_collection("users")
        self.mig_col = db.get_collection("migrations")
        # Clean any test documents
        self.users_col.delete_many({"uid": {"$regex": r"^zz_mig_test_"}})
        self.mig_col.delete_many({"id": {"$regex": r"^test_mig_"}})

    def tearDown(self):
        self.users_col.delete_many({"uid": {"$regex": r"^zz_mig_test_"}})
        self.mig_col.delete_many({"id": {"$regex": r"^test_mig_"}})

    def test_migrate_user_doc_shapes_precedence(self):
        """Landscape in old shapes always overrides poster in catalog_configs."""
        user = {
            "uid": "zz_mig_test_shapes",
            "catalog_configs": {
                "anisync_trending": {"shape": "poster"},
                "mal_watching": {"shape": "landscape"},
            },
            "catalog_shapes": {
                "anisync_trending": "landscape",
                "mal_watching": "poster",
                "mal_completed": "landscape",
            },
        }
        set_fields, unset_fields = migrate_user_doc(user)
        self.assertIn("catalog_shapes", unset_fields)
        cfgs = set_fields.get("catalog_configs", {})
        # Landscape wins for anisync_trending
        self.assertEqual(cfgs["anisync_trending"]["shape"], "landscape")
        # Existing landscape in mal_watching is preserved even though old had poster
        self.assertEqual(cfgs["mal_watching"]["shape"], "landscape")
        # mal_completed gets landscape
        self.assertEqual(cfgs["mal_completed"]["shape"], "landscape")

    def test_migrate_user_doc_poster_art_precedence(self):
        """False in old catalog_poster_arts overrides catalog_configs."""
        user = {
            "uid": "zz_mig_test_art",
            "catalog_configs": {
                "anisync_trending": {"poster_art": True},
            },
            "catalog_poster_arts": {
                "anisync_trending": False,
                "mal_watching": False,
            },
        }
        set_fields, unset_fields = migrate_user_doc(user)
        self.assertIn("catalog_poster_arts", unset_fields)
        cfgs = set_fields.get("catalog_configs", {})
        self.assertFalse(cfgs["anisync_trending"]["poster_art"])
        self.assertFalse(cfgs["mal_watching"]["poster_art"])

    def test_migrate_user_doc_custom_sort_and_shuffles(self):
        """Global custom_sort and discovery shuffle are migrated cleanly."""
        user = {
            "uid": "zz_mig_test_sort_shuffle",
            "shuffle_discovery_catalogs": True,
            "custom_sort_enabled": True,
            "custom_sort_watching_by": "last_updated",
            "custom_sort_watching_order": "desc",
            "custom_sort_planning_by": "score",
            "custom_sort_planning_order": "asc",
            "catalog_configs": {
                "anisync_trending": {"shuffle": False},
            },
        }
        set_fields, unset_fields = migrate_user_doc(user)
        self.assertIn("shuffle_discovery_catalogs", unset_fields)
        self.assertIn("custom_sort_enabled", unset_fields)
        self.assertIn("custom_sort_watching_by", unset_fields)

        cfgs = set_fields.get("catalog_configs", {})
        # anisync_trending already had shuffle=False, must NOT be overwritten
        self.assertFalse(cfgs["anisync_trending"]["shuffle"])
        # anisync_seasonal gets shuffle=True
        self.assertTrue(cfgs["anisync_seasonal"]["shuffle"])
        # mal_watching gets sort_by=last_updated
        self.assertEqual(cfgs["mal_watching"]["sort_by"], "last_updated")
        self.assertEqual(cfgs["mal_watching"]["sort_order"], "desc")
        # mal_plan_to_watch gets sort_by=score
        self.assertEqual(cfgs["mal_plan_to_watch"]["sort_by"], "score")
        self.assertEqual(cfgs["mal_plan_to_watch"]["sort_order"], "asc")

    def test_migrate_user_doc_providers_and_renames(self):
        """Tests backdrop migration, implicit RPDB, and topposters spelling."""
        user = {
            "uid": "zz_mig_test_providers",
            "meta_backdrop_provider": "anilist",
            "rpdb_api_key": "some_key",
            "catalog_configs": {
                "mal_watching": {"poster_provider": "topposters"},
            },
        }
        set_fields, unset_fields = migrate_user_doc(user)
        self.assertEqual(set_fields.get("meta_backdrop_provider"), "tvdb")
        self.assertEqual(set_fields.get("poster_provider"), "rpdb")
        cfgs = set_fields.get("catalog_configs", {})
        self.assertEqual(cfgs["mal_watching"]["poster_provider"], "top_poster")

    def test_behavioral_equivalence_pre_post_migration(self):
        """Behavior before migration using legacy fields matches behavior after migration."""
        old_user = {
            "uid": "zz_mig_test_equiv",
            "shuffle_discovery_catalogs": True,
            "custom_sort_enabled": True,
            "custom_sort_watching_by": "score",
            "custom_sort_watching_order": "desc",
            "catalog_shapes": {"mal_watching": "landscape"},
            "catalog_titles": {"mal_watching": "Currently Watching Anime"},
            "catalog_placements": {"mal_watching": "discover_only"},
            "catalog_poster_arts": {"anisync_trending": False},
        }
        set_fields, unset_fields = migrate_user_doc(old_user)

        new_user = copy.deepcopy(old_user)
        for k in unset_fields:
            new_user.pop(k, None)
        new_user.update(set_fields)

        # 1. Shuffle
        self.assertEqual(
            is_catalog_shuffle_enabled(old_user, "anisync_seasonal"),
            is_catalog_shuffle_enabled(new_user, "anisync_seasonal"),
        )
        self.assertTrue(is_catalog_shuffle_enabled(new_user, "anisync_seasonal"))

        # 2. Sorting
        old_sort = get_catalog_sorting(old_user, "mal_watching", "watching")
        new_sort = get_catalog_sorting(new_user, "mal_watching", "watching")
        self.assertEqual(old_sort, new_sort)
        self.assertEqual(new_sort, (True, "score", "desc"))

        # 3. Shape, Title, Placement in catalog_configs
        cfg = new_user["catalog_configs"]["mal_watching"]
        self.assertEqual(cfg["shape"], "landscape")
        self.assertEqual(cfg["title"], "Currently Watching Anime")
        self.assertEqual(cfg["placement"], "discover_only")
        self.assertFalse(new_user["catalog_configs"]["anisync_trending"]["poster_art"])

    def test_migration_concurrency_and_stale_takeover(self):
        """Tests run-once, active concurrency lock, and stale run takeover."""
        test_mig_id = "test_mig_concurrency"
        now = datetime.now(UTC).replace(tzinfo=None)

        # 1. Already done -> returns immediately
        self.mig_col.insert_one({"id": test_mig_id, "status": "done"})
        with patch("app.services.db.legacy_settings_migration.MIGRATION_ID", test_mig_id):
            with patch("app.services.db.legacy_settings_migration.db", db):
                run_legacy_settings_migration()
        doc = self.mig_col.find_one({"id": test_mig_id})
        self.assertEqual(doc["status"], "done")

        # 2. Currently running (started 5 min ago) -> skipped
        self.mig_col.delete_one({"id": test_mig_id})
        self.mig_col.insert_one({
            "id": test_mig_id,
            "status": "running",
            "started_at": now - timedelta(minutes=5),
        })
        with patch("app.services.db.legacy_settings_migration.MIGRATION_ID", test_mig_id):
            with patch("app.services.db.legacy_settings_migration.db", db):
                run_legacy_settings_migration()
        doc = self.mig_col.find_one({"id": test_mig_id})
        # Did not mark done because it didn't take over
        self.assertEqual(doc["status"], "running")

        # 3. Stale running (started 45 min ago) -> takes over and completes
        self.mig_col.delete_one({"id": test_mig_id})
        self.mig_col.insert_one({
            "id": test_mig_id,
            "status": "running",
            "started_at": now - timedelta(minutes=45),
        })
        with patch("app.services.db.legacy_settings_migration.MIGRATION_ID", test_mig_id):
            with patch("app.services.db.legacy_settings_migration.db", db):
                run_legacy_settings_migration()
        doc = self.mig_col.find_one({"id": test_mig_id})
        self.assertEqual(doc["status"], "done")

    def test_malformed_user_doc_tolerance(self):
        """Malformed user records (None uid, bad shapes, etc.) do not crash the migration."""
        bad_users = [
            {"uid": None, "catalog_shapes": "corrupt"},
            {"uid": "", "catalog_sorts": 12345},
            {"uid": "zz_mig_test_bad1", "catalog_shapes": "not_a_dict"},
            {"uid": "zz_mig_test_bad2", "catalog_titles": None},
            {"uid": "zz_mig_test_bad3", "catalog_poster_arts": 42},
            {"uid": "zz_mig_test_bad4", "catalog_configs": "corrupt_string"},
        ]
        for u in bad_users:
            set_fields, unset_fields = migrate_user_doc(u)
            self.assertIsInstance(set_fields, dict)
            self.assertIsInstance(unset_fields, dict)

    async def test_form_save_writes_only_catalog_configs(self):
        """handle_configure_form writes catalog_configs and never writes old legacy dicts."""
        from app.routes.ui.config_form import handle_configure_form

        user = {
            "uid": "zz_mig_test_form_save",
            "is_guest": True,
            "catalogs": ["anisync_trending"],
        }
        form_data = {
            "sorted_catalogs": "anisync_trending,mal_watching",
            "catalogs_order": "anisync_trending,mal_watching",
            "cat_anisync_trending": "on",
            "shape_anisync_trending": "landscape",
            "enable_discovery_catalogs": "true",
            "catalog_configs": '{"anisync_trending": {"title": "Trending Anime", "shuffle": true}}',
        }
        with isolated_configure_save(user):
            await handle_configure_form(user, form_data)

        # Assert only catalog_configs was written
        self.assertIn("catalog_configs", user)
        self.assertEqual(user["catalog_configs"]["anisync_trending"]["shape"], "landscape")
        self.assertEqual(user["catalog_configs"]["anisync_trending"]["title"], "Trending Anime")
        self.assertTrue(user["catalog_configs"]["anisync_trending"]["shuffle"])

        # None of the old fields exist in user
        for old_field in [
            "catalog_shapes",
            "catalog_titles",
            "catalog_placements",
            "catalog_sorts",
            "catalog_shuffles",
            "catalog_poster_arts",
            "shuffle_discovery_catalogs",
            "custom_sort_enabled",
            "custom_sort_watching_by",
            "dubbed_only_discovery",
        ]:
            self.assertNotIn(old_field, user)

    def test_user_retrieval_prefix_handling(self):
        """get_user('123') does NOT find al_123, but get_user('al_123') finds 123 via stripping."""
        self.users_col.insert_one({"uid": "12345099", "username": "test_plain"})
        self.users_col.insert_one({"uid": "al_998877", "username": "test_prefixed"})

        # Step 4 removal: plain 998877 does NOT find al_998877
        user = get_user("998877")
        self.assertIsNone(user)

        # Step 3 preserved: al_12345099 finds 12345099 via prefix stripping
        user = get_user("al_12345099")
        self.assertIsNotNone(user)
        self.assertEqual(user["uid"], "12345099")

        # Exact match still works for prefixed accounts
        user = get_user("al_998877")
        self.assertIsNotNone(user)
        self.assertEqual(user["uid"], "al_998877")

        self.users_col.delete_one({"uid": "12345099"})
        self.users_col.delete_one({"uid": "al_998877"})

    def test_custom_sort_user_migration(self):
        """Simulates a user with custom_sort_enabled and tests complete migration."""
        live_user_sim = {
            "uid": "zz_mig_test_3000003",
            "catalogs": ["mal_watching", "mal_plan_to_watch", "mal_on_hold", "mal_completed"],
            "custom_sort_enabled": True,
            "custom_sort_watching_by": "last_updated",
            "custom_sort_watching_order": "desc",
            "custom_sort_planning_by": "last_updated",
            "custom_sort_planning_order": "desc",
            "custom_sort_completed_by": "last_updated",
            "custom_sort_completed_order": "desc",
            "custom_sort_on_hold_by": "last_updated",
            "custom_sort_on_hold_order": "desc",
            "custom_sort_dropped_by": "default",
            "custom_sort_dropped_order": "desc",
        }
        set_fields, unset_fields = migrate_user_doc(live_user_sim)
        self.assertIn("catalog_configs", set_fields)
        cfgs = set_fields["catalog_configs"]

        # mal_watching, mal_plan_to_watch, mal_on_hold, mal_completed all receive last_updated desc
        self.assertEqual(cfgs["mal_watching"]["sort_by"], "last_updated")
        self.assertEqual(cfgs["mal_plan_to_watch"]["sort_by"], "last_updated")
        self.assertEqual(cfgs["mal_on_hold"]["sort_by"], "last_updated")
        self.assertEqual(cfgs["mal_completed"]["sort_by"], "last_updated")

        # Discovery catalogs should NOT receive last_updated because last_updated is not allowed for discovery
        for cat in ["anisync_trending", "anisync_seasonal", "anisync_search"]:
            if cat in cfgs:
                self.assertNotEqual(cfgs[cat].get("sort_by"), "last_updated")

        # All custom_sort fields are unset
        self.assertIn("custom_sort_enabled", unset_fields)
        self.assertIn("custom_sort_watching_by", unset_fields)
        self.assertIn("custom_sort_planning_by", unset_fields)
        self.assertIn("custom_sort_completed_by", unset_fields)
        self.assertIn("custom_sort_on_hold_by", unset_fields)
        self.assertIn("custom_sort_dropped_by", unset_fields)


if __name__ == "__main__":
    unittest.main()
