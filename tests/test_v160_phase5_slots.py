import tests  # noqa: F401  isort: skip

import unittest
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch

from quart import Quart

from app.routes.catalog import recommendations
from app.services.recommendations.history import HistoryShows
from app.services.recommendations.slots import (
    SLOT_IDS,
    choose_slot_map,
    publish_slot_snapshot,
    read_or_assign_slots,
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
    from app.routes.manifest.catalogs import SHOW_PAGE_CATALOG_IDS, filter_user_catalogs as _filter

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
