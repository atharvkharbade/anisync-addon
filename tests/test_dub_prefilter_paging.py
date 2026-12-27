import tests  # noqa: F401  isort: skip

import unittest
from unittest.mock import AsyncMock, Mock, patch

import mongomock

from app.factory import create_app
from app.routes.catalog.sorting import prefilter_dubbed_entries
from app.services import dub_service


def dubbed_user(catalog_id):
    return {
        "uid": "u", "mal_access_token": "t", "mal_enabled": True, "hide_nsfw": False,
        "catalog_configs": {catalog_id: {"dubbed": True}},
    }


class DubPrefilterTest(unittest.IsolatedAsyncioTestCase):
    async def test_prefilter_off_returns_same_list(self):
        items = [{"node": {"id": 1}}]
        result, applied = await prefilter_dubbed_entries(items, {}, "mal_watching", lambda i: {})
        self.assertIs(result, items)
        self.assertFalse(applied)

    async def test_prefilter_keeps_raw_entries_by_any_id(self):
        fake_db = mongomock.MongoClient().db
        fake_db.id_cache.insert_one({"kitsu_id": 7, "anilist_id": "70", "mal_id": "700"})
        items = [
            {"mal_id": "41"},                    # direct MAL id, dubbed
            {"mal_id": "42"},                    # direct MAL id, not dubbed
            {"kitsu_id": "7"},                   # resolves through id_cache
            {"anilist_id": "70"},                # resolves through id_cache (string row)
            {},                                  # no ids
            "not-a-dict",
        ]

        def ref(item):
            if not isinstance(item, dict):
                return None
            for field, prefix in (("kitsu_id", "kitsu"), ("anilist_id", "anilist")):
                if item.get(field):
                    return {"id": f"{prefix}:{item[field]}", "mal_id": item.get("mal_id")}
            return {"mal_id": item.get("mal_id")}

        user = {"catalog_configs": {"comb_watching": {"dubbed": True}}}
        with patch.object(dub_service, "db", fake_db), \
             patch.object(dub_service, "get_dubbed_mal_ids", AsyncMock(return_value={41, 700})), \
             patch("app.routes.catalog.sorting.dubs.is_catalog_dubbed_enabled", return_value=True):
            result, applied = await prefilter_dubbed_entries(items, user, "comb_watching", ref)
        self.assertTrue(applied)
        self.assertEqual(result, [items[0], items[2], items[3]])

    async def test_mal_first_page_not_emptied_by_dub_filter(self):
        from app.routes.catalog.watchlist import mal

        catalog_id = "mal_watching"
        # 40 undubbed titles first, then dubbed ones; page size 40.
        data_items = [{"node": {"id": i, "title": f"T{i}"}, "list_status": {"status": "watching"}} for i in range(1, 46)]
        dubbed = {41, 42, 43}
        app = create_app()
        with (
            patch("app.services.db.get_or_refresh_mal_token", AsyncMock(return_value="t")),
            patch.object(mal, "get_cached_mal_user_anime_list", AsyncMock(return_value=data_items)),
            patch.object(mal, "format_catalog_metas_async", side_effect=lambda metas, *_: metas),
            patch.object(dub_service, "get_dubbed_mal_ids", AsyncMock(return_value=dubbed)),
            patch("app.routes.catalog.sorting.dubs.is_catalog_dubbed_enabled", return_value=True),
            patch("app.lib.id_resolver.bulk_resolve_to_kitsu", AsyncMock(return_value={})),
            patch.object(mal, "fetch_anilist_details_in_bulk", AsyncMock(return_value={}), create=True),
        ):
            async with app.test_request_context("/"):
                response = await mal.handle_mal_catalog(dubbed_user(catalog_id), "u", "anime", catalog_id, {})
                metas = (await response.get_json())["metas"]
        ids = sorted(str(m.get("id")) for m in metas)
        self.assertEqual(ids, ["mal:41", "mal:42", "mal:43"])

    async def test_local_kitsu_mapping_keeps_simkl_and_anilist_only_titles(self):
        fake_db = mongomock.MongoClient().db
        fake_db.id_cache.insert_many([{"kitsu_id": 5, "mal_id": "50"}, {"kitsu_id": 6, "mal_id": "60"}])
        items = [{"simkl_id": "900"}, {"anilist_id": "800"}, {"simkl_id": "901"}]
        resolver = Mock(return_value={"simkl:900": "5", "anilist:800": "6"})
        with patch.object(dub_service, "db", fake_db), \
             patch.object(dub_service, "get_dubbed_mal_ids", AsyncMock(return_value={50, 60})), \
             patch("app.routes.catalog.sorting.dubs.is_catalog_dubbed_enabled", return_value=True), \
             patch("app.lib.id_resolver.bulk_resolve_to_kitsu_local", resolver):
            result, _ = await prefilter_dubbed_entries(
                items, {"catalog_configs": {}}, "simkl_watching",
                lambda item: {"anilist_id": item.get("anilist_id"), "simkl_id": item.get("simkl_id"),
                              **({"id": f"anilist:{item['anilist_id']}"} if item.get("anilist_id") else {})},
            )
        self.assertEqual(result, items[:2])

    async def test_simkl_mapping_wins_and_native_kitsu_ids_are_not_borrowed(self):
        fake_db = mongomock.MongoClient().db
        fake_db.id_cache.insert_many([{"kitsu_id": 5, "mal_id": "50"}, {"kitsu_id": 6, "mal_id": "60"}])
        both = {"simkl_id": "900", "anilist_id": "800"}
        resolver = Mock(return_value={"simkl:900": "5", "anilist:800": "6"})
        ref = lambda item: dict(item)
        with patch.object(dub_service, "db", fake_db), \
             patch.object(dub_service, "get_dubbed_mal_ids", AsyncMock(return_value={60})), \
             patch("app.routes.catalog.sorting.dubs.is_catalog_dubbed_enabled", return_value=True), \
             patch("app.lib.id_resolver.bulk_resolve_to_kitsu_local", resolver):
            simkl_result, _ = await prefilter_dubbed_entries([both], {"uid": "u"}, "simkl_watching", ref, prefer=("simkl",))
            raw_kitsu = {"simkl_id": "900", "fallback_id": "kitsu:6"}
            fallback_result, _ = await prefilter_dubbed_entries([raw_kitsu], {"uid": "u"}, "simkl_watching", ref, prefer=("simkl",))
            unmapped = {"simkl_id": "999", "fallback_id": "kitsu:6"}
            unmapped_result, _ = await prefilter_dubbed_entries([unmapped], {"uid": "u"}, "simkl_watching", ref, prefer=("simkl",))
            anilist_result, _ = await prefilter_dubbed_entries([both], {"uid": "u"}, "comb_watching", ref)
            blocked_result, _ = await prefilter_dubbed_entries([both], {"uid": "u"}, "comb_watching", ref, blocked_kitsu_ids={"6"})
        self.assertEqual(simkl_result, [])        # Simkl card resolves to kitsu 5 (MAL 50, not dubbed)
        self.assertEqual(fallback_result, [])     # Simkl mapping wins over the raw kitsu id
        self.assertEqual(unmapped_result, [unmapped])  # no Simkl mapping: raw kitsu 6 (dubbed) is used
        self.assertEqual(anilist_result, [both])  # AniList-first resolves to kitsu 6 (MAL 60, dubbed)
        self.assertEqual(blocked_result, [])      # kitsu 6 belongs to a native row; kitsu 5 is not dubbed

    async def test_simkl_fetch_error_returns_empty_catalog(self):
        from app.routes.catalog.watchlist import simkl

        user = {"uid": "u", "simkl_access_token": "t", "simkl_enabled": True, "catalog_configs": {}}
        app = create_app()
        with patch.object(simkl, "get_cached_simkl_user_anime_list", AsyncMock(side_effect=RuntimeError("down"))), \
             patch.object(simkl, "format_catalog_metas_async", side_effect=lambda metas, *_: metas):
            async with app.test_request_context("/"):
                response = await simkl.handle_simkl_catalog(user, "u", "anime", "simkl_watching", {})
                self.assertEqual((await response.get_json())["metas"], [])


class FribbDoesNotOverrideCacheTest(unittest.TestCase):
    def test_id_cache_hit_survives_fribb_alias(self):
        from app.lib.id_resolver import resolvers

        cache = mongomock.MongoClient().db
        cache.id_cache.insert_one({"kitsu_id": 5, "simkl_id": "900"})
        cache.fribb_mappings.insert_one({"kitsu_id": 6, "anilist_id": "800", "simkl_id": "900"})
        with patch.object(resolvers, "id_cache_collection", cache.id_cache), patch.object(resolvers, "db", cache):
            both = resolvers.bulk_resolve_to_kitsu_local(anilist_ids=["800"], simkl_ids=["900"])
            alone = resolvers.bulk_resolve_to_kitsu_local(simkl_ids=["900"])
        self.assertEqual(both["simkl:900"], "5")
        self.assertEqual(alone["simkl:900"], "5")
        self.assertEqual(both["anilist:800"], "6")


if __name__ == "__main__":
    unittest.main()
