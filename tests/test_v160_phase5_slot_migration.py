import tests  # noqa: F401  isort: skip

import unittest

from app.services.db.legacy_settings_migration import sort_category_for
from app.services.recommendations.slots import SLOT_IDS, normalize_slot_settings, slot_count, visible_slot_ids


class SlotMigrationTest(unittest.TestCase):
    def test_expands_in_place_without_moving_existing_slots(self):
        first, second, third = SLOT_IDS
        user = {
            "catalogs": ["anisync_rec", "anisync_liked", "anisync_loved", first],
            "catalogs_order": ["anisync_rec", "anisync_liked", "anisync_loved", first],
            "catalog_configs": {"anisync_liked": {"shape": "landscape", "title": "Ignore"}, first: {"shape": "poster"}},
        }
        view = normalize_slot_settings(user)
        self.assertEqual(view["catalogs"], ["anisync_rec", second, "anisync_loved", first])
        self.assertEqual(view["catalogs_order"], ["anisync_rec", second, third, "anisync_loved", first])
        self.assertEqual(view["catalog_configs"][first], {"shape": "poster"})
        self.assertEqual(view["catalog_configs"][second], {"shape": "landscape"})
        self.assertEqual(user["catalogs"][1], "anisync_liked")
        self.assertIsNone(sort_category_for(first))

    def test_unsaved_defaults_and_opt_out_are_distinct(self):
        self.assertEqual(visible_slot_ids({}), SLOT_IDS[:2])
        self.assertEqual(visible_slot_ids({"catalogs": ["anisync_loved"]}), ())
        self.assertEqual(visible_slot_ids({"catalogs": []}), ())
        self.assertEqual(visible_slot_ids({"catalogs": [SLOT_IDS[2]], "rec_item_slots": 2}), ())

    def test_slot_count_rejects_invalid_and_clamps_numeric(self):
        self.assertEqual([slot_count(value) for value in ("wrong", 1.3, True, 9, "-1", "3")], [2, 2, 2, 3, 1, 3])
