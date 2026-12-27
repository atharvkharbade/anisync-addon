import tests  # noqa: F401  isort: skip

import unittest
from contextlib import ExitStack
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

from quart import Quart

from app.api.kitsu import LibraryResult
from app.factory import create_app
from app.routes.catalog.watchlist.combined import fetcher, handler
from app.routes.catalog.watchlist.combined import handler as combined_handler
from app.routes.catalog.watchlist.combined.airing import compute_comb_flags
from app.routes.catalog.watchlist.combined.merger import merge_tracker_entries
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
    from app.routes.manifest.catalogs import SHOW_PAGE_CATALOG_IDS
    from app.routes.manifest.catalogs import filter_user_catalogs as _filter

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


def _mal(mal_id: int, title: str = "Show"):
    return {"node": {"id": mal_id, "title": title}, "list_status": {"status": "watching", "num_episodes_watched": 1}}


def _al(al_id: int, mal_id: int | None = None, title: str = "Show"):
    media = {"id": al_id, "title": {"romaji": title}}
    if mal_id is not None:
        media["idMal"] = mal_id
    return {"media": media, "progress": 1}


def _simkl(simkl_id: int, mal_id: int | None = None, al_id: int | None = None, title: str = "Show"):
    ids = {"simkl": simkl_id}
    if mal_id is not None:
        ids["mal"] = mal_id
    if al_id is not None:
        ids["anilist"] = al_id
    return {"show": {"title": title, "ids": ids}, "status": "watching"}


def _kitsu(kitsu_id: int, title: str = "Show"):
    return {
        "kitsu_id": str(kitsu_id),
        "status": "current",
        "progress": 1,
        "updatedAt": "2026-12-14T12:00:00Z",
        "anime": {"titles": {"en": title}, "posterImage": {}, "episodeCount": 12},
    }


class TestCombinedMergerSimklMismatch(unittest.TestCase):
    def test_mal_and_anilist_agreement_merges_despite_different_simkl_id(self):
        # Apothecary Diaries S3: MAL 61987 + AniList agree, Simkl groups seasons under 2830472 vs mapping 2909052.
        merged = merge_tracker_entries(
            [_mal(61987, "Apothecary S3")],
            [_al(180000, mal_id=61987, title="Apothecary S3")],
            [_simkl(2830472, mal_id=61987, al_id=180000, title="Apothecary")],
            [_kitsu(50021, "Apothecary S3")],
            {"50021": {"mal_id": "61987", "anilist_id": "180000", "simkl_id": "2909052"}},
        )
        self.assertEqual(len(merged), 1)
        self.assertEqual(merged[0]["kitsu_id"], "50021")
        self.assertEqual(merged[0]["mal_id"], "61987")
        self.assertIsNotNone(merged[0]["mal_item"])
        self.assertIsNotNone(merged[0]["kitsu_item"])

    def test_simkl_row_for_other_season_does_not_block_primary_merge(self):
        # Simkl 2909052 is tagged MAL 62841 / AniList 200927 (another entry),
        # while Kitsu 50021 maps to MAL 61987 + Simkl 2909052. The MAL/AniList row must still merge.
        merged = merge_tracker_entries(
            [_mal(61987, "Apothecary S3")],
            [_al(195516, mal_id=61987, title="Apothecary S3")],
            [_simkl(2909052, mal_id=62841, al_id=200927, title="Apothecary")],
            [_kitsu(50021, "Apothecary S3")],
            {"50021": {"mal_id": "61987", "anilist_id": "195516", "simkl_id": "2909052"}},
        )
        kitsu_rows = [item for item in merged if item.get("kitsu_item")]
        self.assertEqual(len(kitsu_rows), 1)
        self.assertEqual(kitsu_rows[0]["mal_id"], "61987")
        self.assertIsNotNone(kitsu_rows[0]["mal_item"])
        self.assertIsNotNone(kitsu_rows[0]["anilist_item"])
        # The Simkl row for the other entry stays on its own (dropped later as Simkl-only in Watching).
        self.assertEqual(len(merged), 2)
        self.assertTrue(any(item.get("simkl_id") == "2909052" and not item.get("kitsu_item") for item in merged))

    def test_conflicting_mal_or_anilist_stays_separate(self):
        merged = merge_tracker_entries(
            [_mal(100)],
            [_al(200, mal_id=100)],
            [],
            [_kitsu(50)],
            {"50": {"mal_id": "100", "anilist_id": "999"}},
        )
        self.assertEqual(len(merged), 2)

    def test_simkl_only_mismatch_without_primary_agreement_stays_separate(self):
        merged = merge_tracker_entries(
            [],
            [],
            [_simkl(111)],
            [_kitsu(50)],
            {"50": {"simkl_id": "222"}},
        )
        self.assertEqual(len(merged), 2)


class TestCombinedWatchingSimklOnlyFilter(unittest.IsolatedAsyncioTestCase):
    async def _run_handler(self, user, *, mal_list=(), al_list=(), simkl_list=(), mal_raises=False, al_raises=False):
        captured = {}

        async def fake_render(
            _user, _uid, _ctype, _cid, comb_status, _filters, _offset, _limit, tracker_lists, kitsu_entries, *, drop_simkl_only=False
        ):
            items = merge_tracker_entries(*tracker_lists, kitsu_entries, {})
            if comb_status == "watching" and drop_simkl_only:
                items = [
                    i for i in items
                    if not (i.get("simkl_item") and not i.get("mal_item") and not i.get("anilist_item") and not i.get("kitsu_item"))
                ]
            captured["items"] = items
            captured["drop_simkl_only"] = drop_simkl_only
            return [], False

        async def fake_mal(*_a, **_kw):
            if mal_raises:
                raise RuntimeError("mal down")
            return list(mal_list)

        async def fake_al(*_a, **_kw):
            if al_raises:
                raise RuntimeError("al down")
            return {"lists": [{"entries": list(al_list)}]}

        app = create_app()
        with (
            patch.object(combined_handler, "_render_combined_list", side_effect=fake_render),
            patch.object(combined_handler, "active_kitsu_link", return_value=None),
            patch("app.services.db.get_or_refresh_mal_token", AsyncMock(return_value="mal-tok")),
            patch("app.routes.catalog.watchlist.combined.fetcher.get_cached_mal_user_anime_list", side_effect=fake_mal),
            patch("app.routes.catalog.watchlist.combined.fetcher.get_cached_anilist_user_anime_list", side_effect=fake_al),
            patch("app.routes.catalog.watchlist.combined.fetcher.get_cached_simkl_user_anime_list", AsyncMock(return_value=list(simkl_list))),
        ):
            async with app.test_request_context("/u1/catalog/anime/comb_watching.json"):
                await combined_handler.handle_combined_catalog(user, "u1", "anime", "comb_watching", {})
        return captured

    async def test_drops_simkl_only_watching_when_mal_succeeds(self):
        user = {"uid": "u1", "mal_access_token": "m", "simkl_access_token": "s"}
        res = await self._run_handler(user, mal_list=[_mal(1)], simkl_list=[_simkl(10, mal_id=1), _simkl(20)])
        self.assertTrue(res["drop_simkl_only"])
        self.assertEqual([i["mal_id"] for i in res["items"]], ["1"])

    async def test_keeps_simkl_only_watching_when_only_simkl_connected(self):
        user = {"uid": "u1", "simkl_access_token": "s"}
        res = await self._run_handler(user, simkl_list=[_simkl(20)])
        self.assertFalse(res["drop_simkl_only"])
        self.assertEqual([i["simkl_id"] for i in res["items"]], ["20"])

    async def test_keeps_simkl_only_watching_when_primary_fetches_fail(self):
        user = {"uid": "u1", "mal_access_token": "m", "anilist_token": "a", "anilist_id": "99", "simkl_access_token": "s"}
        res = await self._run_handler(user, simkl_list=[_simkl(20)], mal_raises=True, al_raises=True)
        self.assertFalse(res["drop_simkl_only"])
        self.assertEqual([i["simkl_id"] for i in res["items"]], ["20"])
