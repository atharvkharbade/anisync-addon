import tests  # noqa: F401  isort: skip

import unittest
from contextlib import ExitStack
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

from quart import Quart

from app.api.kitsu import LibraryResult
from app.routes.catalog.watchlist.combined import fetcher, handler
from app.routes.catalog.watchlist.combined.airing import compute_comb_flags
from app.routes.catalog.watchlist.combined.merger import merge_tracker_entries
from app.routes.manifest.catalogs import filter_user_catalogs
from app.services.db import ids


def kitsu(kitsu_id, status="current", **fields):
    return {
        "id": f"row-{kitsu_id}",
        "kitsu_id": str(kitsu_id),
        "status": status,
        "progress": 2,
        "anime": {"canonicalTitle": f"Kitsu {kitsu_id}", "episodeCount": 12},
        **fields,
    }


ANILIST = {"progress": 1, "media": {"id": 10, "title": {"english": "AniList title"}, "episodes": 12}}



def _listed(user):
    """Catalogs from the user's settings, without the always-on show-page link catalogs."""
    from app.routes.manifest.catalogs import SHOW_PAGE_CATALOG_IDS, filter_user_catalogs as _filter

    return [cat for cat in _filter(user) if cat["id"] not in SHOW_PAGE_CATALOG_IDS]

class TestKitsuCombinedMerge(unittest.TestCase):
    def test_mapping_can_bridge_two_provider_rows_without_title_matching(self):
        mal = {"node": {"id": 20}}
        rows = merge_tracker_entries([mal], [ANILIST], [], [kitsu(30), kitsu(31, anime=None)], {
            "30": {"anilist_id": "10", "mal_id": "20"},
        })
        self.assertEqual([row["kitsu_id"] for row in rows], ["30", "31"])
        self.assertEqual(rows[0]["anilist_item"], ANILIST)
        self.assertEqual(rows[0]["mal_item"], mal)
        self.assertIsNone(rows[1]["anilist_id"])

    def test_two_native_ids_claiming_one_provider_row_stay_separate(self):
        rows = merge_tracker_entries([], [ANILIST], [], [kitsu(30), kitsu(31)], {
            "30": {"anilist_id": "10"}, "31": {"anilist_id": "10"},
        })
        self.assertEqual(len(rows), 3)
        self.assertEqual([row["anilist_id"] for row in rows], ["10", None, None])

    def test_authoritative_lookup_merges_provider_aliases_and_rejects_conflicts(self):
        cache = MagicMock()
        fribb = MagicMock()
        cache.find.return_value = [
            {"kitsu_id": 30, "anilist_id": "10", "simkl": 123},
            {"kitsu_id": 31, "anilist_id": "11"},
        ]
        fribb.find.return_value = [
            {"kitsu_id": 30, "mal_id": "20"},
            {"kitsu_id": 31, "anilist_id": "99"},
        ]
        with patch.object(ids, "id_cache_collection", cache), patch.object(ids, "db", fribb_mongo := MagicMock()):
            fribb_mongo.fribb_mappings = fribb
            result = ids.get_authoritative_aliases_by_kitsu({"30", "31", "9999"})
        self.assertEqual(result, {"30": {"anilist_id": "10", "mal_id": "20", "simkl_id": "123"}})
        self.assertEqual(cache.find.call_args.args[0]["is_fallback"], {"$ne": True})

    def test_airing_uses_mapped_anilist_only_id_and_kitsu_progress(self):
        now = int(datetime(2026, 2, 2, tzinfo=UTC).timestamp())
        row = merge_tracker_entries([], [], [], [kitsu(30)], {"30": {"anilist_id": "10"}})[0]
        bulk = {"anilist:10": {
            "status": "RELEASING", "nextAiringEpisode": {"episode": 4, "airingAt": now + 400000}
        }}
        self.assertTrue(compute_comb_flags(row, bulk, now)[0])
        row["kitsu_item"]["progress"] = 3
        self.assertFalse(compute_comb_flags(row, bulk, now)[0])


class TestKitsuCombinedCatalog(unittest.IsolatedAsyncioTestCase):
    user = {"uid": "canonical", "kitsu_link_id": "link", "kitsu_user_id": "2", "kitsu_enabled": True}

    async def render(self, kitsu_result, *, active_link="link", current=True, catalog_id="comb_watching", limit=10):
        result = AsyncMock(side_effect=kitsu_result if isinstance(kitsu_result, Exception) else None)
        if not isinstance(kitsu_result, Exception):
            result.return_value = kitsu_result
        app = Quart(__name__)
        with ExitStack() as stack:
            for mock in (
                patch.object(handler, "active_kitsu_link", return_value=active_link),
                patch.object(handler, "kitsu_link_is_current", return_value=current),
                patch.object(handler, "fetch_combined_tracker_lists", AsyncMock(return_value=([], [ANILIST], []))),
                patch.object(fetcher, "get_cached_kitsu_library", result),
                patch.object(handler, "get_authoritative_aliases_by_kitsu", side_effect=lambda kids: {
                    kid: {"anilist_id": "10"} for kid in kids if kid == "30"
                }),
                patch.object(handler, "bulk_resolve_to_kitsu", AsyncMock(return_value={})),
                patch.object(handler, "fetch_anilist_details_in_bulk", AsyncMock(return_value={})),
                patch.object(handler, "schedule_watchlist_kitsu_resolution"),
                patch.object(handler, "format_catalog_metas_async", AsyncMock(side_effect=lambda metas, *_: metas)),
            ):
                stack.enter_context(mock)
            async with app.test_request_context(f"/catalog?limit={limit}"):
                response = await handler.handle_combined_catalog(
                    {**self.user, "anilist_token": "mock-token"}, "canonical", "anime", catalog_id, {}
                )
        return response, result

    async def test_status_filtered_and_native_cards_sorted_before_pagination(self):
        library = LibraryResult([
            kitsu(30, updatedAt="2026-01-01T00:00:00Z"),
            kitsu(31, updatedAt="2026-01-02T00:00:00Z"),
            kitsu(32, status="completed", updatedAt="2026-01-03T00:00:00Z"),
        ], True)
        response, remote = await self.render(library, limit=2)
        self.assertEqual(response.headers["Cache-Control"], "private, no-store")
        metas = (await response.get_json())["metas"]
        self.assertEqual([meta["id"] for meta in metas], ["kitsu:31", "kitsu:30"])
        self.assertEqual(metas[1]["name"], "AniList title")
        self.assertIn("Progress: 2 / 12", metas[1]["description"])
        remote.assert_awaited_once_with({**self.user, "anilist_token": "mock-token"}, "link", "current")

    async def test_kitsu_failure_is_uncached_and_disabled_skips_library(self):
        response, _ = await self.render(TimeoutError(), catalog_id="comb_dropped")
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertEqual((await response.get_json())["metas"][0]["id"], "anilist:10")
        response, remote = await self.render(LibraryResult([], True), active_link=None)
        remote.assert_not_awaited()
        self.assertTrue(response.headers["Cache-Control"].startswith("public"))

    async def test_partial_results_and_relink_do_not_leak_previous_account(self):
        library = LibraryResult([kitsu(30)], False)
        response, _ = await self.render(library)
        self.assertEqual(response.headers["Cache-Control"], "private, no-store")
        response, _ = await self.render(library, current=False)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertEqual((await response.get_json())["metas"][0]["id"], "anilist:10")

    def test_manifest_hides_standalone_only_in_combined_and_respects_expiry(self):
        user = {**self.user, "catalogs": ["kitsu_current", "comb_watching"]}
        with patch("app.routes.manifest.catalogs.get_kitsu_grant", return_value={"link_id": "link"}) as grant:
            self.assertEqual([row["id"] for row in _listed(user)], ["kitsu_current", "anisync_search"])
            combined_user = {**user, "combine_watchlists": True}
            self.assertEqual([row["id"] for row in _listed(combined_user)], ["comb_watching", "anisync_search"])
            grant.return_value = {"token_expired": True}
            self.assertEqual([row["id"] for row in _listed(combined_user)], ["anisync_search"])
        self.assertEqual(user["catalogs"], ["kitsu_current", "comb_watching"])
