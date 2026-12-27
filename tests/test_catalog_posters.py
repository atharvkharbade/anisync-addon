import tests  # noqa: F401  isort: skip

import unittest
import run  # noqa: F401  (loads the app so catalog modules import in order)
from unittest.mock import MagicMock, patch

from app.lib import catalog_posters


def meta(n, **extra):
    return {"poster": f"https://img/{n}.jpg", "kitsu_id": str(n), **extra}


class TestRecommendationEditorRows(unittest.TestCase):
    def rows(self, live, slot_map=None):
        cache = MagicMock()
        cache.find_one.return_value = {"slot_map": slot_map or {}}
        with patch("app.services.recommendations.slots.live_row_names", return_value=live), \
             patch("app.services.recommendations.cache.recommendations_cache_collection", cache):
            live_names, rows = catalog_posters.recommendation_editor_rows({"uid": "u", "title_language": "english"})
        return live_names, [(item_id, name) for item_id, name, source in rows if source == "rec"]

    def test_linked_rows_carry_their_show_or_a_neutral_name(self):
        slot = {"titles": {"english": "Frieren"}, "verb": "loved", "items": [{"id": "x"}]}
        live, rows = self.rows(True, {"anisync_item_1": slot})
        self.assertTrue(live)
        self.assertEqual(catalog_posters.UNNAMED_SLOT, "Because you watched")
        self.assertIn(("anisync_item_1", "Because you loved Frieren"), rows)
        self.assertIn(("anisync_item_2", catalog_posters.UNNAMED_SLOT), rows)
        self.assertFalse([name for _, name in rows if "Slot" in name])

    def test_unlinked_users_get_one_fixed_name_row(self):
        live, rows = self.rows(False)
        self.assertFalse(live)
        self.assertEqual(
            [item_id for item_id, _ in rows],
            ["anisync_rec", "anisync_loved", "anisync_liked", "anisync_theme"],
        )

    def test_collapse_keeps_position_and_first_slot_settings(self):
        user = catalog_posters.collapse_editor_slots({
            "rec_item_slots": 1,
            "rec_theme_rows": 2,
            "catalogs": ["anisync_rec", "anisync_item_2", "anisync_theme_1", "anisync_theme_2"],
            "catalogs_order": [
                "anisync_rec", "anisync_item_1", "anisync_item_2", "anisync_theme_1", "anisync_theme_2", "anisync_loved",
            ],
            "catalog_configs": {"anisync_item_1": {"shape": "landscape"}, "anisync_theme_1": {"shape": "landscape"}},
        })
        self.assertEqual(user["catalogs"], ["anisync_rec", "anisync_theme"])
        self.assertEqual(
            user["catalogs_order"],
            ["anisync_rec", "anisync_liked", "anisync_theme", "anisync_loved"],
        )
        self.assertEqual(user["catalog_configs"]["anisync_liked"], {"shape": "landscape"})
        self.assertEqual(user["catalog_configs"]["anisync_theme"], {"shape": "landscape"})

    def test_saving_the_fixed_row_applies_to_every_slot(self):
        from app.routes.ui.config_form import _catalog_form_changes

        draft = _catalog_form_changes({}, {
            "sorted_catalogs": "anisync_rec,anisync_liked,anisync_theme",
            "cat_anisync_rec": "on", "cat_anisync_liked": "on", "cat_anisync_theme": "on",
            "catalog_configs": '{"anisync_liked": {"shape": "landscape"}, "anisync_theme": {"shape": "landscape"}}',
        }, edit_kitsu=False)
        self.assertEqual(
            draft["catalogs"][:7],
            [
                "anisync_rec",
                "anisync_item_1", "anisync_item_2", "anisync_item_3",
                "anisync_theme_1", "anisync_theme_2", "anisync_theme_3",
            ],
        )
        for slot in ("anisync_item_1", "anisync_item_2", "anisync_item_3"):
            self.assertEqual(draft["catalog_configs"][slot].get("shape"), "landscape")
        for theme in ("anisync_theme_1", "anisync_theme_2", "anisync_theme_3"):
            self.assertEqual(draft["catalog_configs"][theme].get("shape"), "landscape")
