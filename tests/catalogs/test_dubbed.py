import tests  # noqa: F401  isort: skip

import asyncio
import json
import unittest
from unittest import mock
from unittest.mock import AsyncMock, Mock, patch

import mongomock

from app.factory import create_app
from app.routes.catalog.sorting import prefilter_dubbed_entries
from app.routes.manifest import user_manifest
from app.services import dub_service
from app.services.dub_service import SUPPORTED_DUB_LANGUAGES, filter_dubbed, get_dubbed_mal_ids, normalize_dub_language

app = create_app()


class TestDubbedCatalogs(unittest.IsolatedAsyncioTestCase):

    def test_dub_language_normalization(self):
        self.assertEqual(normalize_dub_language("EN"), "english")
        self.assertEqual(normalize_dub_language("english"), "english")
        self.assertEqual(normalize_dub_language("ger"), "german")
        self.assertEqual(normalize_dub_language("DE"), "german")
        self.assertEqual(normalize_dub_language("es"), "spanish")
        self.assertEqual(normalize_dub_language("FR"), "french")
        self.assertEqual(normalize_dub_language("unknown_lang"), "english")
        self.assertIn("english", SUPPORTED_DUB_LANGUAGES)
        self.assertIn("spanish", SUPPORTED_DUB_LANGUAGES)

    async def test_dub_service_cache_and_lookup(self):
        # The Kitsu -> MAL lookup reads the shared id_cache; make sure the real mapping is present.
        from app.services.db import db
        db.get_collection("id_cache").update_one(
            {"kitsu_id": 7442}, {"$setOnInsert": {"kitsu_id": 7442, "mal_id": 16498}}, upsert=True,
        )
        # Attack on Titan (MAL ID 16498) is dubbed in English
        self.enterContext(patch("app.services.dub_service._get_mydublist_ids", AsyncMock(return_value={16498, 1535})))
        self.assertEqual(await get_dubbed_mal_ids("english"), {16498, 1535})

        sample_list = [
            {"id": "kitsu:7442", "name": "Attack on Titan", "genres": ["Action"]},
            {"id": "kitsu:999999999", "name": "Nonexistent Fictional Anime"},
        ]
        filtered = await filter_dubbed(sample_list, "english")
        self.assertEqual([m["name"] for m in filtered], ["Attack on Titan"])

    @patch("app.routes.install_access.lookup_user_key")
    async def test_manifest_clean_discovery_catalogs(self, mock_get_user):
        mock_get_user.return_value = ({
            "catalogs": ["anisync_spotlight", "anisync_trending", "anisync_seasonal"],
            "enable_discovery_catalogs": True,
            "catalog_configs": {
                "anisync_trending": {"audio": "dubbed", "dubbed": True},
            },
            "dubbed_language": "english",
        }, "token")

        async with app.test_request_context("/12345678/manifest.json"):
            resp = await user_manifest("12345678")
            self.assertEqual(resp.status_code, 200)
            manifest = json.loads((await resp.get_data()).decode("utf-8"))

        manifest_cat_ids = [c["id"] for c in manifest.get("catalogs", [])]
        # Clean discovery catalogs are present
        self.assertIn("anisync_trending", manifest_cat_ids)
        self.assertIn("anisync_spotlight", manifest_cat_ids)
        self.assertIn("anisync_seasonal", manifest_cat_ids)
        # No duplicate / repetitive dubbed catalogs clutter the manifest
        self.assertNotIn("anisync_dubbed_trending", manifest_cat_ids)
        self.assertNotIn("anisync_dubbed_seasonal", manifest_cat_ids)
        self.assertNotIn("anisync_dubbed_popular", manifest_cat_ids)
        self.assertNotIn("anisync_dubbed_movies", manifest_cat_ids)

    @patch("app.routes.catalog.get_user")
    async def test_catalog_route_dubbed_discovery(self, mock_get_user):
        from app.routes.catalog import handle_catalog
        mock_get_user.return_value = {
            "uid": "12345678",
            "catalogs": ["anisync_trending"],
            "enable_discovery_catalogs": True,
            "catalog_configs": {
                "anisync_trending": {"audio": "dubbed", "dubbed": True},
            },
            "dubbed_language": "english",
        }

        async with app.test_request_context("/12345678/catalog/anime/anisync_trending.json"):
            resp = await handle_catalog("12345678", "anime", "anisync_trending")
            self.assertEqual(resp.status_code, 200)
            data = json.loads((await resp.get_data()).decode("utf-8"))
            metas = data.get("metas", [])
            self.assertIsInstance(metas, list)

    @patch("app.routes.catalog.get_user")
    async def test_catalog_route_dubbed_only_seasonal_and_spotlight(self, mock_get_user):
        from app.routes.catalog import handle_catalog
        mock_get_user.return_value = {
            "uid": "12345678",
            "catalogs": ["anisync_seasonal", "anisync_spotlight"],
            "enable_discovery_catalogs": True,
            "catalog_configs": {
                "anisync_seasonal": {"audio": "dubbed", "dubbed": True},
                "anisync_spotlight": {"audio": "dubbed", "dubbed": True},
            },
            "dubbed_language": "english",
        }

        for cat_id in ["anisync_seasonal", "anisync_spotlight"]:
            async with app.test_request_context(f"/12345678/catalog/anime/{cat_id}.json"):
                resp = await handle_catalog("12345678", "anime", cat_id)
                self.assertEqual(resp.status_code, 200)
                data = json.loads((await resp.get_data()).decode("utf-8"))
                self.assertIsInstance(data.get("metas", []), list)

    def test_is_catalog_dubbed_enabled(self):
        from app.routes.catalog import is_catalog_dubbed_enabled

        # 1. Per-catalog dubbed = True
        user1 = {
            "catalog_configs": {
                "anisync_trending": {"dubbed": True},
                "anisync_seasonal": {"dubbed": False},
                "anisync_rec": {"audio": "dubbed"}
            }
        }
        self.assertTrue(is_catalog_dubbed_enabled(user1, "anisync_trending"))
        self.assertFalse(is_catalog_dubbed_enabled(user1, "anisync_seasonal"))
        self.assertTrue(is_catalog_dubbed_enabled(user1, "anisync_rec"))
        self.assertFalse(is_catalog_dubbed_enabled(user1, "anisync_spotlight"))

        # 2. Per-catalog audio = 'all' or missing is False
        user2 = {
            "catalog_configs": {
                "anisync_trending": {"audio": "all"}
            }
        }
        self.assertFalse(is_catalog_dubbed_enabled(user2, "anisync_trending"))
        self.assertFalse(is_catalog_dubbed_enabled(user2, "anisync_spotlight"))
        self.assertFalse(is_catalog_dubbed_enabled(user2, "anisync_rec"))

    @patch("app.routes.catalog.get_user")
    async def test_per_catalog_dubbed_filter_applied(self, mock_get_user):
        from app.routes.catalog import handle_catalog
        mock_get_user.return_value = {
            "uid": "12345678",
            "catalogs": ["anisync_trending", "anisync_rec"],
            "enable_discovery_catalogs": True,
            "enable_recommendations": True,
            "catalog_configs": {
                "anisync_trending": {"audio": "dubbed", "dubbed": True},
                "anisync_rec": {"audio": "dubbed", "dubbed": True}
            },
            "dubbed_language": "english",
        }

        async with app.test_request_context("/12345678/catalog/anime/anisync_trending.json"):
            resp = await handle_catalog("12345678", "anime", "anisync_trending")
            self.assertEqual(resp.status_code, 200)
            data = json.loads((await resp.get_data()).decode("utf-8"))
            self.assertIsInstance(data.get("metas", []), list)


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


class AniListDubLookupTest(unittest.TestCase):
    def test_string_and_int_anilist_rows_resolve_in_one_batch(self):
        fake_db = mongomock.MongoClient().db
        fake_db.id_cache.insert_many([
            {"kitsu_id": 1, "anilist_id": "100", "mal_id": "10"},
            {"kitsu_id": 2, "anilist_id": 200, "mal_id": "20"},
            {"kitsu_id": 3, "mal_id": "30"},
        ])
        metas = [{"id": "anilist:100"}, {"id": "anilist:200"}, {"id": "kitsu:3"}, {"id": "anilist:999"}]
        with mock.patch.object(dub_service, "db", fake_db), \
             mock.patch.object(dub_service, "get_dubbed_mal_ids", mock.AsyncMock(return_value={10, 20, 30})):
            kept = asyncio.run(dub_service.filter_dubbed(metas))
        self.assertEqual([m["id"] for m in kept], ["anilist:100", "anilist:200", "kitsu:3"])


class HiddenCatalogDubFilterTest(unittest.IsolatedAsyncioTestCase):
    async def test_dub_filter_runs_before_paging(self):
        from app.services import show_page_catalogs as spc

        app = create_app()
        raw = [{"id": i, "isAdult": False} for i in range(120)]
        metas = [{"id": f"kitsu:{i}", "kitsu_id": str(i), "dubbed": i % 2 == 0} for i in range(120)]

        async def _dub(items, user, catalog_id):
            return [m for m in items if m["dubbed"]]

        async def _passthrough(items, *a, **k):
            return items

        with (
            patch.object(spc, "_read_raw_cache", return_value=raw),
            patch.object(spc, "_anilist_media_to_metas", AsyncMock(return_value=metas)),
            patch.object(spc, "apply_catalog_dub_filter", side_effect=_dub) as dub_mock,
            patch.object(spc, "apply_content_filters", side_effect=_passthrough),
            patch.object(spc, "format_catalog_metas_async", side_effect=_passthrough),
        ):
            async with app.test_request_context("/x"):
                resp = await spc.handle_show_page_catalog(
                    {"uid": "u1", "hide_nsfw": False}, "u1", "anime", "anisync_genre", {"genre": "Action", "skip": "50"}
                )
                body = await resp.get_json()

        dub_mock.assert_called_once()
        ids = [m["id"] for m in body["metas"]]
        # 60 dubbed titles: page two holds the last 10, all dubbed, none repeated from page one.
        self.assertEqual(len(ids), 10)
        self.assertTrue(all(int(i.split(":")[1]) % 2 == 0 for i in ids))
        self.assertEqual(ids[0], "kitsu:100")
