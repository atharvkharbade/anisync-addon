import tests  # noqa: F401  isort: skip

import datetime
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import httpx

from app.api import anilist, kitsu, mal, mdblist
from app.factory import create_app
from app.lib.log import redact
from app.routes.catalog import custom
from app.routes.catalog.discovery import builder, handler
from app.routes.catalog.watchlist import common
from app.routes.catalog.watchlist.anilist import handle_anilist_catalog
from app.routes.catalog.watchlist.kitsu import handle_kitsu_catalog
from app.routes.manifest.catalogs import filter_user_catalogs
from app.routes.ui import config_form
from app.services.db import kitsu_grants
from app.services.db.account_cleanup import clear_deleted_account

CATALOG_ID = "anisync_custom_a1b2c3d4"
MDB_TARGET = {"list_id": "42"}


class MemoryCatalogCache:
    def __init__(self):
        self.docs = {}

    def find_one(self, query):
        self.last_query = query
        return self.docs.get(query["cache_key"])

    def update_one(self, query, update, *, upsert):
        self.docs[query["cache_key"]] = update["$set"]

    def delete_one(self, query):
        self.docs.pop(query["cache_key"], None)

    def delete_many(self, query):
        for key, entry in list(self.docs.items()):
            if all(entry.get(field) == value for field, value in query.items()):
                del self.docs[key]


class Phase9SecurityTests(unittest.IsolatedAsyncioTestCase):
    async def test_mdblist_cache_is_scoped_to_owner_and_key(self):
        cache = MemoryCatalogCache()
        accounts = Mock(find_one=Mock(return_value={"_id": "account"}))
        db = Mock(get_collection=Mock(side_effect={"users": accounts, "custom_catalog_cache": cache}.get))
        items = AsyncMock(side_effect=[
            ([{"title": "Private title"}], 1),
            mdblist.MdbListError("Forbidden", status=403),
            ([{"title": "Replacement list"}], 1),
        ])
        with (
            patch.object(custom, "db", db),
            patch.object(mdblist, "fetch_mdblist_items", items),
            patch.object(custom, "map_mdblist_items_via_fribb", side_effect=lambda rows: (rows, 1, 1)),
        ):
            args = {"owner_uid": "owner", "mdblist_api_key": "first-key"}
            first = await custom.fetch_custom_catalog_items("mdblist", MDB_TARGET, **args)
            self.assertEqual(await custom.fetch_custom_catalog_items("mdblist", MDB_TARGET, **args), first)
            self.assertEqual(items.await_count, 1)
            with self.assertRaises(mdblist.MdbListError):
                await custom.fetch_custom_catalog_items("mdblist", MDB_TARGET, owner_uid="owner")
            with self.assertRaises(mdblist.MdbListError):
                await custom.fetch_custom_catalog_items("mdblist", MDB_TARGET, **{**args, "owner_uid": "other"})
            replacement = await custom.fetch_custom_catalog_items("mdblist", MDB_TARGET, **{**args, "mdblist_api_key": "second-key"})
            self.assertNotEqual(first, replacement)
            self.assertEqual(items.await_count, 3)
            self.assertNotIn("first-key", repr(cache.docs))
            custom.evict_mdblist_key_cache("owner", "first-key")
            self.assertEqual(len(cache.docs), 1)
            self.assertEqual(next(iter(cache.docs.values()))["key_digest"], custom.mdblist_key_digest("second-key"))

    async def test_denials_evict_stale_cache_and_never_return_private_data(self):
        for error_status in (401, 403, 404, 429, 503):
            with self.subTest(error_status=error_status):
                query = {"owner_uid": "owner", "mdblist_api_key": "known-key"}
                stale = {"metas": [{"id": "kitsu:9"}], "expires_at": datetime.datetime(2000, 1, 1)}
                collection = Mock(find_one=Mock(return_value=stale))
                with (
                    patch.object(custom.db, "get_collection", return_value=collection),
                    patch.object(mdblist, "fetch_mdblist_items", new=AsyncMock(
                        side_effect=mdblist.MdbListError("Upstream response", status=error_status),
                    )),
                ):
                    if error_status in (429, 503):
                        self.assertEqual((await custom.fetch_custom_catalog_items("mdblist", MDB_TARGET, **query))[0], stale["metas"])
                        collection.delete_one.assert_not_called()
                    else:
                        with self.assertRaises(mdblist.MdbListError):
                            await custom.fetch_custom_catalog_items("mdblist", MDB_TARGET, **query)
                        self.assertEqual(collection.delete_one.call_args.args[0]["owner_uid"], "owner")

    def test_account_deletion_evicts_owned_catalog_cache(self):
        db = MagicMock()
        with patch("app.services.db.account_cleanup.clear_accounts"):
            clear_deleted_account(db, "owner", ["install-token"])
        self.assertIn(unittest.mock.call.delete_many({"owner_uid": "owner"}), db.get_collection.return_value.mock_calls)

    async def test_preview_uses_fixed_owner_route_and_redacts_secrets(self):
        app = create_app()
        client = app.test_client()
        payload = {"kind": "anilist_search", "params": {}}
        for path, status in (("/custom-catalog/preview", 401), ("/test-token/custom-catalog/preview", 404)):
            response = await client.post(path, json=payload)
            self.assertEqual(response.status_code, status)
        with (
            patch("app.routes.auth.access.owning_user", return_value={"uid": "owner"}),
            patch.object(custom, "preview_custom_catalog", new=AsyncMock(return_value=({"ok": True}, 200))) as preview,
        ):
            response = await client.post("/custom-catalog/preview", json=payload)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        preview.assert_awaited_once_with({"uid": "owner"}, payload)
        self.assertNotIn("secret-token", redact("/secret-token/custom-catalog/preview"))
        self.assertEqual(redact("GET https://api.mdblist.com/?apikey=secret"), "GET https://api.mdblist.com/?apikey=[redacted]")

    async def test_saved_key_used_for_preview_and_cleared_only_on_explicit_save(self):
        app = create_app()
        user = {"uid": "owner", "mdblist_api_key": "saved-key"}
        with patch.object(custom, "fetch_custom_catalog_items", new=AsyncMock(return_value=([], 0, 0))) as fetch:
            await custom.preview_custom_catalog(user, {"kind": "mdblist", "params": MDB_TARGET})
            self.assertEqual(fetch.call_args.kwargs["mdblist_api_key"], "saved-key")
            await custom.preview_custom_catalog(user, {"kind": "mdblist", "params": MDB_TARGET, "mdblist_api_key": "replacement"})
            self.assertFalse(fetch.call_args.kwargs["use_cache"])

        def save(original, draft, form, edit_kitsu, migrated):
            return dict(draft), 200

        async with app.test_request_context("/configure", method="POST", headers={"Accept": "application/json"}):
            with (
                patch.object(config_form, "_save_preferences", side_effect=save),
                patch.object(custom, "evict_mdblist_key_cache") as evict,
                patch.object(config_form, "invalidate_user_watchlist_cache"),
            ):
                result = await config_form.handle_configure_form(user, {})
                self.assertTrue(result["mdblist_key_saved"])
                self.assertNotIn("saved-key", repr(result))
                evict.assert_not_called()
                result = await config_form.handle_configure_form(user, {"mdblist_api_key": ""})
                self.assertFalse(result["mdblist_key_saved"])
                evict.assert_called_once_with("owner", "saved-key")

    async def test_new_and_changed_targets_are_validated_but_rename_is_local(self):
        entry = {"id": CATALOG_ID, "kind": "mdblist", "name": "Original", "params": MDB_TARGET}
        renamed = {**entry, "name": "Renamed"}
        changed = {**entry, "params": {"list_id": "99"}}
        load = AsyncMock(side_effect=mdblist.MdbListError("MDBList list was not found.", status=404))
        with patch.object(custom, "fetch_custom_catalog_items", load):
            await custom.validate_custom_catalog_changes("owner", [entry], [renamed], "k", "k")
            load.assert_not_awaited()
            for old, new in (([], entry), ([entry], changed)):
                with self.assertRaisesRegex(ValueError, "not found"):
                    await custom.validate_custom_catalog_changes("owner", old, [new], "k", "k")
                self.assertFalse(load.call_args.kwargs["allow_stale"])

    async def test_preview_rejects_noninteger_values_and_missing_anilist_custom_list(self):
        for value in (float("inf"), 7.5, True, "1e2", {}, 101):
            with self.subTest(value=value):
                _, status = await custom.preview_custom_catalog(
                    {"uid": "owner"}, {"kind": "anilist_search", "params": {"minScore": value}},
                )
                self.assertEqual(status, 400)
        payload = {"data": {"MediaListCollection": {"lists": [{"name": "Actual", "isCustomList": True, "entries": []}]}}}
        with patch.object(anilist, "_gql", new=AsyncMock(return_value=payload)):
            self.assertEqual(await anilist.get_public_user_list("owner", "custom:Actual"), [])
            with self.assertRaisesRegex(anilist.AnilistAPIError, "custom list was not found"):
                await anilist.get_public_user_list("owner", "custom:Missing")

    async def test_mal_redirect_and_mdblist_dot_slugs_are_rejected(self):
        requests = []

        async def redirect(request):
            requests.append(request)
            return httpx.Response(302, headers={"Location": "https://elsewhere.invalid/"})

        async with httpx.AsyncClient(transport=httpx.MockTransport(redirect)) as client:
            with patch.object(mal, "get_client", return_value=client), patch.object(mal, "_client_id", return_value="client"):
                with self.assertRaises(mal.MalPublicListError):
                    await mal.get_public_user_animelist("owner")
        self.assertEqual(len(requests), 1)
        self.assertEqual(requests[0].headers["X-MAL-CLIENT-ID"], "client")
        for target in ("owner/.", "../list", "https://mdblist.com/lists/owner/.."):
            with self.assertRaises(ValueError):
                mdblist.parse_mdblist_input(target)


class Phase9CatalogRegressions(unittest.IsolatedAsyncioTestCase):
    def test_remove_import_settings_but_keep_vanished_anilist_row_preferences(self):
        anilist_id = "anilist_custom_a1b2c3d4e5"
        user = {
            "uid": "owner", "custom_catalogs": [], "catalogs": [CATALOG_ID, anilist_id],
            "catalogs_order": [CATALOG_ID, anilist_id], "catalog_configs": {
                CATALOG_ID: {"shape": "landscape"}, anilist_id: {"title": "My name"},
            },
        }
        change = config_form._catalog_form_changes(user, {"sorted_catalogs": ""}, False)
        self.assertNotIn(CATALOG_ID, change["catalogs"])
        self.assertNotIn(CATALOG_ID, change["catalogs_order"])
        self.assertEqual(change["catalog_configs"], {anilist_id: {"title": "My name"}})

    async def test_import_filters_before_pagination_and_shuffle_is_stable(self):
        app = create_app()
        user = {
            "uid": "owner", "custom_catalogs": [{"id": CATALOG_ID, "kind": "mdblist", "params": MDB_TARGET}],
            "catalog_configs": {CATALOG_ID: {"shuffle": True, "audio": "dubbed"}},
        }
        raw = [{"id": f"kitsu:{n}", "kitsu_id": str(n), "poster": f"https://img.invalid/{n}"} for n in range(1, 7)]
        no_dub = AsyncMock(side_effect=lambda metas, *_: [m for m in metas if m["id"] != "kitsu:2"])
        async with app.test_request_context("/owner/catalog/anime/custom.json?limit=2"):
            with (
                patch.object(custom, "fetch_custom_catalog_items", new=AsyncMock(side_effect=[
                    (raw, 6, 6), (list(reversed(raw)), 6, 6), (raw, 6, 6),
                ])),
                patch("app.routes.catalog.formatting.get_known_nsfw_kitsu_ids", return_value={"1"}),
                patch.object(custom, "apply_catalog_dub_filter", no_dub),
                patch.object(custom, "format_catalog_metas_async", new=AsyncMock(side_effect=lambda metas, *_: metas)),
            ):
                first = await custom.handle_custom_catalog(user, "owner", "anime", CATALOG_ID, {})
                second = await custom.handle_custom_catalog(user, "owner", "anime", CATALOG_ID, {"skip": "2"})
                preview, _ = await custom.preview_custom_catalog(user, {"kind": "mdblist", "params": MDB_TARGET, "catalog_id": CATALOG_ID})
        seen = [m["kitsu_id"] for response in (first, second) for m in (await response.get_json())["metas"]]
        self.assertCountEqual(seen, ["3", "4", "5", "6"])
        self.assertEqual(first.headers["Cache-Control"], "private, no-store")
        self.assertEqual(preview["count"], 4)
        self.assertEqual(set(preview["posters"]), {f"https://img.invalid/{n}" for n in range(3, 7)})

    async def test_kitsu_favourites_apply_manifest_gates_and_filter_before_skip(self):
        app = create_app()
        user = {"uid": "owner", "catalogs": ["kitsu_favourites"], "kitsu_user_id": "22"}
        def anime(rating):
            return {"ageRating": rating, "canonicalTitle": "Title"}
        library = kitsu.LibraryResult([
            {"kitsu_id": "1", "anime": anime("R18")},
            {"kitsu_id": "2", "anime": anime("PG")},
            {"kitsu_id": "3", "anime": anime("PG")},
        ], complete=True)
        fetch = AsyncMock(return_value=library)
        async with app.test_request_context("/owner/catalog/anime/kitsu_favourites.json?limit=1"):
            with (
                patch("app.routes.catalog.watchlist.kitsu.active_kitsu_link", return_value="link"),
                patch("app.routes.catalog.watchlist.kitsu.kitsu_link_is_current", return_value=True),
                patch("app.routes.catalog.watchlist.kitsu.get_cached_kitsu_favorites", fetch),
                patch("app.routes.catalog.watchlist.kitsu.apply_catalog_dub_filter", new=AsyncMock(
                    side_effect=lambda metas, *_: [m for m in metas if m["kitsu_id"] != "2"],
                )),
                patch("app.routes.catalog.watchlist.kitsu.format_catalog_metas_async", new=AsyncMock(
                    side_effect=lambda metas, *_: metas,
                )),
                patch("app.routes.catalog.formatting.get_known_nsfw_kitsu_ids", return_value=set()),
            ):
                hidden = await handle_kitsu_catalog({**user, "combine_watchlists": True, "catalogs": []}, "owner", "anime", "kitsu_favourites", {})
                self.assertEqual(await hidden.get_json(), {"metas": []})
                fetch.assert_not_awaited()
                visible = await handle_kitsu_catalog({**user, "combine_watchlists": True}, "owner", "anime", "kitsu_favourites", {})
        self.assertEqual((await visible.get_json())["metas"][0]["id"], "kitsu:3")

    async def test_anilist_refresh_reconciles_manifest_and_partitions_extra_caches(self):
        vanished = "anilist_custom_" + anilist.anilist_custom_list_key("Vanished")
        current = "anilist_custom_" + anilist.anilist_custom_list_key("Still here")
        user = {
            "uid": "owner", "anilist_id": "123", "anilist_token": "token",
            "catalogs": [vanished, current], "catalog_configs": {vanished: {"shape": "landscape"}},
        }
        cache = Mock(find_one=Mock(return_value=None))
        users = Mock(update_one=Mock(return_value=SimpleNamespace(modified_count=1)))
        lists = [{"name": "Still here", "isCustomList": True, "entries": []}]
        with (
            patch("app.services.db.db.get_collection", return_value=cache),
            patch("app.services.db.users_collection", users),
            patch.object(anilist, "get_user_custom_anime_lists", new=AsyncMock(return_value=lists)),
            patch.object(anilist, "get_user_favourites", new=AsyncMock(return_value=[])),
            patch("app.services.stremio_catalog_push.request_push") as push,
        ):
            await common.get_cached_anilist_custom_lists("owner", "token", 123)
            await common.get_cached_anilist_favourites("owner", "token", 456)
        discovered = users.update_one.call_args.args[1]["$set"]
        self.assertEqual([entry["key"] for entry in discovered["anilist_custom_lists"]], [current.removeprefix("anilist_custom_")])
        self.assertEqual([call.args[0]["anilist_id"] for call in cache.find_one.call_args_list], [123, 456])
        self.assertEqual([call.args[0]["anilist_id"] for call in cache.update_one.call_args_list], [123, 456])
        push.assert_called_once_with("owner")
        with patch("app.routes.manifest.catalogs.get_kitsu_grant", return_value=None):
            ids = [row["id"] for row in filter_user_catalogs({**user, **discovered})]
            replaced = [row["id"] for row in filter_user_catalogs({**user, **discovered, "anilist_id": "789"})]
        self.assertIn(current, ids)
        self.assertNotIn(vanished, ids)
        self.assertNotIn(current, replaced)
        self.assertEqual(user["catalog_configs"][vanished]["shape"], "landscape")
        app = create_app()
        async with app.test_request_context("/owner/catalog/anime/anilist_favourites.json"):
            with patch("app.routes.catalog.watchlist.anilist.get_cached_anilist_favourites", new=AsyncMock()) as fetch:
                hidden = await handle_anilist_catalog(
                    {**user, "catalogs": [], "combine_watchlists": True},
                    "owner", "anime", "anilist_favourites", {},
                )
                self.assertEqual(await hidden.get_json(), {"metas": []})
                fetch.assert_not_awaited()
                fetch.return_value = []
                await handle_anilist_catalog(
                    {**user, "catalogs": ["anilist_favourites"], "combine_watchlists": True},
                    "owner", "anime", "anilist_favourites", {},
                )
                fetch.assert_awaited_once()

    def test_kitsu_first_link_keeps_favourites_off(self):
        user = {"uid": "owner", "catalogs": ["anisync_search"]}
        profile = {"id": "22", "username": "owner", "avatar": ""}
        credentials = {"access_token": "access", "refresh_token": "refresh", "expires_at": datetime.datetime(2030, 1, 1)}
        users = Mock(update_one=Mock(return_value=SimpleNamespace(matched_count=1)))
        with (
            patch.object(kitsu_grants, "grants", return_value=Mock(find_one=Mock(return_value=None))),
            patch.object(kitsu_grants, "users_collection", users),
        ):
            self.assertTrue(kitsu_grants._link_kitsu(user, profile, credentials, None))
        settings = users.update_one.call_args.args[1]["$set"]
        self.assertIn("kitsu_current", settings["catalogs"])
        self.assertNotIn("kitsu_favourites", settings["catalogs"])

    async def test_bounded_upstream_pagination_and_normalized_flags(self):
        async def mal_page(path, params):
            offset = params["offset"]
            return {"data": [{"node": {"id": i + 1, "nsfw": "black" if i == 0 else "gray"}}
                             for i in range(offset, offset + params["limit"])], "paging": {"next": "ignored"}}

        with patch.object(mal, "_mal_public_get", new=AsyncMock(side_effect=mal_page)) as get:
            rows = await mal.get_public_user_animelist("owner")
        self.assertEqual(len(rows), 500)
        self.assertEqual([call.args[1]["offset"] for call in get.call_args_list], [0, 100, 200, 300, 400])
        metas = builder.map_mal_ranking_to_metas(rows[:2], {}, keep_unmapped=True)
        self.assertEqual([meta["id"] for meta in metas], ["mal:1", "mal:2"])
        self.assertEqual([meta["nsfw"] for meta in metas], [True, False])

        async def mdblist_page(url, **kwargs):
            offset = kwargs["params"]["offset"]
            return httpx.Response(
                200, headers={"X-Total-Items": "1300", "X-Has-More": "true"},
                json={"items": [{"rank": i, "adult": 1} for i in range(offset, offset + mdblist.PAGE_SIZE)]},
            )

        with patch.object(mdblist, "get_client", return_value=Mock(get=AsyncMock(side_effect=mdblist_page))) as client:
            items, total = await mdblist.fetch_mdblist_items("key", MDB_TARGET)
        self.assertEqual((len(items), total, client.return_value.get.await_count), (1000, 1300, 5))
        metas, _, _ = custom.map_mdblist_items_via_fribb(
            [{"imdb_id": "tt1", "adult": 1}], Mock(find=Mock(return_value=[{"imdb_id": "tt1", "kitsu_id": 1}])),
        )
        self.assertTrue(metas[0]["isAdult"])

    async def test_mdblist_preview_uses_mapped_metadata_as_poster_fallback(self):
        data = {"data": {"attributes": {"posterImage": {"large": "https://img.invalid/mapped.jpg"}}}}
        with (
            patch.object(custom, "fetch_custom_catalog_items", new=AsyncMock(return_value=(
                [{"id": "kitsu:1", "kitsu_id": "1"}], 1, 1300,
            ))),
            patch("app.routes.meta.fetchers.fetch_kitsu_meta", new=AsyncMock(return_value=data)),
            patch("app.routes.catalog.formatting.get_known_nsfw_kitsu_ids", return_value=set()),
        ):
            preview, status = await custom.preview_custom_catalog(
                {"uid": "owner", "mdblist_api_key": "k"}, {"kind": "mdblist", "params": MDB_TARGET},
            )
        self.assertEqual(status, 200)
        self.assertEqual(preview["total"], 1300)
        self.assertIn("first 1000 of 1300", preview["message"])
        self.assertEqual(preview["posters"], ["https://img.invalid/mapped.jpg"])


class Phase9DiscoverRegressions(unittest.IsolatedAsyncioTestCase):
    async def test_seasonal_cold_rebuild_uses_selected_source_and_blend_subrow(self):
        app = create_app()
        name = "anisync_seasonal"
        docs = {(name, "anilist"): {"metas": [{"id": "anilist:1"}]}}

        def find_one(query):
            source = query["source"]
            return docs.get((query["catalog_id"], source if isinstance(source, str) else None))

        user = {"uid": "owner", "enable_discovery_catalogs": True, "discover_source": "mal", "hide_nsfw": False}
        async with app.test_request_context("/owner/catalog/anime/anisync_seasonal.json"):
            with (
                patch.object(handler.db, "get_collection", return_value=Mock(find_one=Mock(side_effect=find_one))),
                patch.object(handler, "trigger_discovery_catalogs_prefetch") as trigger,
                patch.object(handler, "format_catalog_metas_async", new=AsyncMock(side_effect=lambda metas, *_: metas)),
            ):
                # Cold miss returns [] with short cache headers and triggers background refresh.
                cold = await handler.handle_discovery_catalog(user, "owner", "anime", name, {"genre": "Fall"})
                self.assertEqual((await cold.get_json())["metas"], [])
                self.assertIn("max-age=30", cold.headers.get("Cache-Control", ""))
                trigger.assert_called_once_with(wake=True)

                # Once the background rebuild populates the cache, the selected source and blend sub-row are served.
                docs[(name, "mal")] = {"metas": [{"id": "mal:1", "season": "FALL"}]}
                docs[(name + ":Fall", None)] = {"metas": [{"id": "kitsu:1"}]}
                docs[(name + ":Summer", None)] = {"metas": [{"id": "kitsu:2"}]}
                for season, expected in (("Fall", "mal:1"), ("Summer", "kitsu:2")):
                    req = await handler.handle_discovery_catalog(user, "owner", "anime", name, {"genre": season})
                    self.assertEqual((await req.get_json())["metas"][0]["id"], expected)

    async def test_jikan_trending_fallback_uses_only_current_and_previous_seasons(self):
        now = datetime.datetime.now(datetime.UTC)
        season = ("WINTER", "SPRING", "SUMMER", "FALL")[(now.month - 1) // 3]
        prev_year, prev_season = builder._prev_season_pair(now.year, season)
        airing = [
            {"mal_id": 1, "year": 1999, "season": "fall"},
            {"mal_id": 2, "year": now.year, "season": season.lower()},
            {"mal_id": 3, "year": prev_year, "season": prev_season.lower()},
        ]
        supplemental = dict.fromkeys((
            "jikan_pop", "jikan_top", "jikan_movies", "jikan_season_now", "jikan_schedule", "jikan_fav",
            "kitsu_pop", "kitsu_rating", "kitsu_airing", "kitsu_season", "kitsu_movie",
        ), [])
        supplemental["jikan_airing"] = airing
        collection = Mock(update_one=Mock(return_value=SimpleNamespace(matched_count=0)))
        with (
            patch.object(builder.db, "get_collection", return_value=collection),
            patch.object(anilist, "_gql", new=AsyncMock(return_value={})),
            patch.object(builder, "fetch_supplemental_discovery_data", new=AsyncMock(return_value=supplemental)),
            patch.object(builder, "bulk_resolve_to_kitsu", new=AsyncMock(
                return_value={"mal:1": "11", "mal:2": "22", "mal:3": "33"},
            )),
            patch.object(mal, "get_anime_ranking", new=AsyncMock(return_value=[])),
            patch.object(mal, "get_seasonal_anime", new=AsyncMock(return_value=[])),
            patch("app.lib.meta_providers.bg_warm_anizip", new=AsyncMock()),
        ):
            await builder.update_discovery_catalogs_cache()
        documents = [call.args[1]["$set"] for call in collection.update_one.call_args_list]
        trending = next(doc for doc in documents if doc.get("source") == "mal" and doc["catalog_id"] == "anisync_trending")
        self.assertEqual([m["id"] for m in trending["metas"]], ["kitsu:22", "kitsu:33"])
