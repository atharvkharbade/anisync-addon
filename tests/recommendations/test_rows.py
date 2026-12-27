import tests  # noqa: F401  isort: skip

import unittest
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

from quart import Quart

import run
from app.lib import catalog_posters
from app.routes.catalog import recommendations
from app.services.db.legacy_settings_migration import sort_category_for
from app.services.recommendations.history import HistoryShows
from app.services.recommendations.slots import (
    SLOT_IDS,
    choose_slot_map,
    normalize_slot_settings,
    publish_slot_snapshot,
    read_or_assign_slots,
    slot_count,
    visible_slot_ids,
)


def row(anime_id, assigned_at=None, **fields):
    return {
        "seed_anilist_id": str(anime_id),
        "title": f"Series {anime_id}",
        "franchise": anime_id,
        "verb": "loved",
        "items": [{"id": f"anilist:{anime_id + 10}", "name": f"Title {anime_id + 10}"}],
        **({"assigned_at": assigned_at} if assigned_at else {}),
        **fields,
    }


def _listed(user):
    """Catalogs from the user's settings, without the always-on show-page link catalogs."""
    from app.routes.manifest.catalogs import SHOW_PAGE_CATALOG_IDS
    from app.routes.manifest.catalogs import filter_user_catalogs as _filter

    return [cat for cat in _filter(user) if cat["id"] not in SHOW_PAGE_CATALOG_IDS]


class SlotTest(unittest.IsolatedAsyncioTestCase):
    now = datetime(2026, 2, 1, tzinfo=UTC)

    def test_daily_hold_and_incomplete_freeze(self):
        slot = SLOT_IDS[0]
        original = row(1, self.now - timedelta(hours=19))
        user = {"rec_item_slots": 1}
        cache = {"slot_map": {slot: original}, "slot_candidates": [row(2)]}
        self.assertEqual(choose_slot_map(user, cache, self.now)[slot], original)
        later = self.now + timedelta(days=2)
        # Even a late manifest request waits for a successful rebuild.
        self.assertEqual(choose_slot_map(user, cache, later)[slot], original)
        cache["rotate_requested_at"] = later
        self.assertEqual(choose_slot_map(user, cache, later)[slot]["seed_anilist_id"], "2")
        self.assertEqual(choose_slot_map(user, {**cache, "history_complete": False}, later)[slot], original)

    def test_dropped_seed_can_be_replaced_early(self):
        slot = SLOT_IDS[0]
        current = {"slot_map": {slot: row(1, self.now, invalid=True)}, "slot_candidates": [row(2)]}
        self.assertEqual(choose_slot_map({"rec_item_slots": 1}, current, self.now)[slot]["seed_anilist_id"], "2")

    def test_manifest_cas_loser_rereads_winner(self):
        slot = SLOT_IDS[0]
        winner = {slot: row(2, self.now)}
        with patch("app.services.recommendations.slots.recommendations_cache_collection") as collection:
            collection.find_one.side_effect = [
                {"slot_candidates": [row(1)], "rebuild_revision": 2},
                {"slot_map": winner},
            ]
            collection.find_one_and_update.return_value = None
            self.assertEqual(read_or_assign_slots({"uid": "u", "rec_item_slots": 1}), winner)
        query, change = collection.find_one_and_update.call_args.args
        self.assertEqual(query, {"uid": "u", "map_revision": {"$exists": False}, "rebuild_revision": 2})
        self.assertEqual(change["$unset"], {"liked_items": ""})

    def test_partial_history_rebuild_preserves_assigned_row(self):
        slot = SLOT_IDS[0]
        history = HistoryShows()
        history.complete = False
        old = row(1, self.now)
        with (
            patch("app.services.recommendations.slots.recommendations_cache_collection") as collection,
            patch("app.services.recommendations.slots.publish_recommendations", return_value=True) as publish,
        ):
            collection.find_one.return_value = {"slot_map": {slot: old}, "map_revision": 5}
            self.assertTrue(publish_slot_snapshot("uid", "owner", {}, history, [], []))
        self.assertEqual(publish.call_args.args[2]["slot_map"], {slot: old})
        self.assertEqual(publish.call_args.kwargs["conditions"], {"map_revision": 5})

    def test_manifest_names_selected_title_and_inherits_shape(self):
        user = {
            "uid": "u",
            "enable_catalogs": False,
            "enable_search": False,
            "enable_recommendations": True,
            "catalogs": ["anisync_liked"],
            "title_language": "japanese",
            "catalog_titles": {SLOT_IDS[0]: "Custom"},
            "catalog_shapes": {"anisync_liked": "landscape"},
        }
        slots = {SLOT_IDS[0]: row(1, titles={"native": "名前"})}
        with (
            patch("app.routes.manifest.catalogs.read_or_assign_slots", return_value=slots),
            patch("app.routes.manifest.catalogs.live_row_names", return_value=True),
        ):
            catalogs = _listed(user)
        self.assertEqual(
            [(cat["id"], cat["name"], cat["posterShape"]) for cat in catalogs],
            [
                (SLOT_IDS[0], "Because you loved 名前", "landscape"),
            ],
        )

    def test_unlinked_manifest_keeps_one_fixed_name_row(self):
        user = {
            "uid": "u",
            "enable_catalogs": False,
            "enable_search": False,
            "enable_recommendations": True,
            "catalogs": ["anisync_rec", SLOT_IDS[0], SLOT_IDS[1], "anisync_loved"],
            "catalog_configs": {SLOT_IDS[0]: {"shape": "landscape"}},
        }
        slots = {SLOT_IDS[0]: row(1), SLOT_IDS[1]: row(2)}
        with (
            patch("app.routes.manifest.catalogs.read_or_assign_slots", return_value=slots),
            patch("app.routes.manifest.catalogs.live_row_names", return_value=False),
        ):
            catalogs = _listed(user)
        self.assertEqual(
            [(cat["id"], cat["name"], cat["posterShape"]) for cat in catalogs],
            [
                ("anisync_rec", "Top Picks for You", "poster"),
                ("anisync_liked", "More from your Watchlist", "landscape"),
                ("anisync_loved", "Inspired by your Favorites", "poster"),
            ],
        )

    def test_unlinked_row_stays_off_when_only_hidden_slots_are_checked(self):
        user = {
            "uid": "u",
            "enable_catalogs": False,
            "enable_search": False,
            "enable_recommendations": True,
            "rec_item_slots": 1,
            "catalogs": [SLOT_IDS[2]],
        }
        with (
            patch("app.routes.manifest.catalogs.read_or_assign_slots", return_value={}),
            patch("app.routes.manifest.catalogs.live_row_names", return_value=False),
        ):
            self.assertEqual(_listed(user), [])

    def test_live_row_names_needs_a_refreshing_app(self):
        from app.services.recommendations import slots as slot_module

        class Grants:
            def __init__(self, found):
                self.found = found

            def find_one(self, query, projection):
                return {"_id": query["_id"]} if self.found else None

        for stremio, nuvio, expected in ((True, False, True), (False, True, True), (False, False, False)):
            with patch("app.services.db.playback_grants.grants", lambda provider, s=stremio, n=nuvio: Grants(s if provider == "stremio" else n)):
                self.assertIs(slot_module.live_row_names("u"), expected)
        self.assertFalse(slot_module.live_row_names(""))

    async def test_legacy_response_uses_last_liked_then_union(self):
        app = Quart(__name__)
        slot = SLOT_IDS[0]
        legacy_item = {"id": "mal:5", "name": "Former"}
        assigned = row(1, self.now)
        user = {"enable_recommendations": True, "rec_item_slots": 2}
        data = [
            {"liked_items": [legacy_item]},
            {"slots_ever_assigned": True, "slot_map": {slot: assigned, SLOT_IDS[1]: assigned}},
        ]
        with (
            patch.object(recommendations, "get_cached_recommendations", side_effect=data),
            patch.object(recommendations, "trigger_recommendation_update_background"),
            patch.object(recommendations, "format_catalog_metas_async", AsyncMock(side_effect=lambda items, *_: items)),
        ):
            async with app.test_request_context("/"):
                old = await recommendations.handle_recommendations_catalog(user, "u", "anime", "anisync_liked", {})
                new = await recommendations.handle_recommendations_catalog(user, "u", "anime", "anisync_liked", {})
        self.assertEqual(await old.get_json(), {"metas": [legacy_item]})
        self.assertEqual(await new.get_json(), {"metas": assigned["items"]})
        self.assertEqual(old.headers["Cache-Control"], "private, no-store")
        self.assertEqual(new.headers["Cache-Control"], "private, no-store")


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
