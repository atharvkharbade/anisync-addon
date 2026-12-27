import tests  # noqa: F401  isort: skip

import datetime
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import httpx

from app.api import anilist, kitsu, mal, mdblist
from app.api import mdblist as mdblist_api
from app.factory import create_app
from app.routes.catalog import custom
from app.routes.catalog.custom import (
    MAX_CUSTOM_CATALOGS,
    canonicalize_custom_params,
    custom_catalog_cache_key,
    fetch_custom_catalog_items,
    handle_custom_catalog,
    map_mdblist_items_via_fribb,
    preview_custom_catalog,
    validate_custom_catalogs_list,
)
from app.routes.catalog.discovery import builder
from app.routes.catalog.watchlist import common
from app.routes.catalog.watchlist.anilist import handle_anilist_catalog
from app.routes.catalog.watchlist.kitsu import handle_kitsu_catalog
from app.routes.manifest.catalogs import filter_user_catalogs
from app.routes.ui import config_form
from app.routes.ui.config_form import _MANIFEST_CATALOG_FIELDS, handle_configure_form, possible_cats_for_user
from app.services.db import kitsu_grants


class TestImportedCatalogs(unittest.IsolatedAsyncioTestCase):
    def test_validation_per_kind_rejects_bad_inputs(self):
        # Bad usernames
        with self.assertRaises(ValueError):
            canonicalize_custom_params("anilist_user", {"username": "a", "list": "CURRENT"})
        with self.assertRaises(ValueError):
            canonicalize_custom_params("mal_user", {"username": "bad user!", "status": "watching"})

        # Unknown genre & tag & >3 limit
        with self.assertRaises(ValueError):
            canonicalize_custom_params("anilist_search", {"genres": ["NotAGenre"]})
        with self.assertRaises(ValueError):
            canonicalize_custom_params("anilist_search", {"tags": ["NotATag"]})
        with self.assertRaises(ValueError):
            canonicalize_custom_params("anilist_search", {"genres": ["Action", "Comedy", "Drama", "Fantasy"]})

        # Non-MDBList URL rejected (SSRF protection)
        with self.assertRaises(ValueError):
            canonicalize_custom_params("mdblist", {"list_url": "https://evil.example/lists/a/b"})

        # Valid MDBList URL / slug / numeric ID parsed cleanly
        self.assertEqual(
            canonicalize_custom_params("mdblist", {"list_url": "https://mdblist.com/lists/alice/top-anime"}),
            {"user": "alice", "list": "top-anime"},
        )
        self.assertEqual(canonicalize_custom_params("mdblist", {"list_url": "98765"}), {"list_id": "98765"})

        # Overlong name & >20 entries
        with self.assertRaises(ValueError):
            validate_custom_catalogs_list([{"kind": "anilist_search", "name": "x" * 61, "params": {}}])
        too_many = [{"kind": "anilist_search", "name": f"List {i}", "params": {}} for i in range(MAX_CUSTOM_CATALOGS + 1)]
        with self.assertRaises(ValueError):
            validate_custom_catalogs_list(too_many)

    def test_server_generated_ids_cannot_be_spoofed(self):
        existing = [{"id": "anisync_custom_a1b2c3d4", "kind": "anilist_search", "name": "Keep", "params": {"sort": "POPULARITY_DESC"}}]
        submitted = [
            {"id": "anisync_custom_a1b2c3d4", "kind": "anilist_search", "name": "Keep Renamed", "params": {"sort": "SCORE_DESC"}},
            {"id": "anisync_custom_deadbeef", "kind": "anilist_search", "name": "Spoofed", "params": {"sort": "TRENDING_DESC"}},
        ]
        result = validate_custom_catalogs_list(submitted, existing_entries=existing)
        self.assertEqual(result[0]["id"], "anisync_custom_a1b2c3d4")
        self.assertNotEqual(result[1]["id"], "anisync_custom_deadbeef")
        self.assertRegex(result[1]["id"], r"^anisync_custom_[0-9a-f]{8}$")

    def test_canonical_cache_keys_ignore_param_order(self):
        k1 = custom_catalog_cache_key("anilist_search", {"genres": ["Action", "Comedy"], "tags": ["Isekai", "Magic"], "sort": "SCORE_DESC"})
        k2 = custom_catalog_cache_key("anilist_search", {"sort": "SCORE_DESC", "tags": ["Magic", "Isekai"], "genres": ["Comedy", "Action"]})
        self.assertEqual(k1, k2)

    def test_mdblist_fribb_mapping_counts_and_first_season_dedup(self):
        fake_col = MagicMock()
        fake_col.find.return_value = [
            {"imdb_id": "tt01", "kitsu_id": "1002", "mal_id": "12"},  # Season 2 arrives first
            {"imdb_id": "tt01", "kitsu_id": "1001", "mal_id": "11"},
            {"tmdb_movie_id": 555, "kitsu_id": "2001", "anilist_id": "22"},
            {"tmdb_tv_id": 555, "kitsu_id": "1999", "anilist_id": "20"},
            {"tmdb_id": 556, "kitsu_id": "2002", "anilist_id": "23"},
        ]
        items = [
            {"imdb_id": "tt01", "title": "Attack on Titan", "mediatype": "show"},
            {"tmdb_id": 555, "title": "Your Name", "mediatype": "movie"},
            {"imdb_id": "tt99", "title": "Non-Anime Movie", "mediatype": "movie"},
            {"tmdb_id": 556, "title": "Untyped legacy mapping", "mediatype": "movie"},
        ]
        metas, matched, total = map_mdblist_items_via_fribb(items, fribb_col=fake_col)
        self.assertEqual(total, 4)
        self.assertEqual(matched, 2)
        self.assertEqual([m["id"] for m in metas], ["kitsu:1001", "kitsu:2001"])

    async def test_handler_pipeline_nsfw_dub_sort_skip_and_unknown_id(self):
        app = create_app()
        entry = {"id": "anisync_custom_12345678", "kind": "anilist_search", "name": "Filtered", "params": {"sort": "SCORE_DESC"}}
        user = {
            "uid": "u1",
            "hide_nsfw": True,
            "title_language": "english",
            "custom_catalogs": [entry],
            "catalog_configs": {entry["id"]: {"sort_by": "score", "sort_order": "desc"}},
        }
        raw_metas = [
            {"id": "kitsu:1", "type": "series", "name": "Low", "score": 6.0, "isAdult": False, "kitsu_id": "1"},
            {"id": "kitsu:2", "type": "series", "name": "Adult", "score": 9.9, "isAdult": True, "kitsu_id": "2"},
            {"id": "kitsu:3", "type": "series", "name": "High", "score": 9.1, "isAdult": False, "kitsu_id": "3"},
        ]

        async with app.test_request_context(f"/u1/catalog/anime/{entry['id']}.json"):
            with patch(
                "app.routes.catalog.custom.fetch_custom_catalog_items",
                new=AsyncMock(return_value=(raw_metas, 3, 3)),
            ), patch(
                "app.routes.catalog.custom.apply_catalog_dub_filter",
                new=AsyncMock(side_effect=lambda m, u, c: m),
            ), patch(
                "app.routes.catalog.custom.format_catalog_metas_async",
                new=AsyncMock(side_effect=lambda m, u, t, c: m),
            ):
                resp = await handle_custom_catalog(user, "u1", "anime", entry["id"], {"skip": "0"})
                body = await resp.get_json()
                self.assertEqual([m["id"] for m in body["metas"]], ["kitsu:3", "kitsu:1"])

                # Skip pagination
                resp_skip = await handle_custom_catalog(user, "u1", "anime", entry["id"], {"skip": "1"})
                body_skip = await resp_skip.get_json()
                self.assertEqual([m["id"] for m in body_skip["metas"]], ["kitsu:1"])

                # Unknown ID -> empty metas
                resp_unk = await handle_custom_catalog(user, "u1", "anime", "anisync_custom_00000000", {})
                self.assertEqual(await resp_unk.get_json(), {"metas": []})

    async def test_stale_cache_served_on_mdblist_429(self):
        expired = datetime.datetime.now(datetime.UTC).replace(tzinfo=None) - datetime.timedelta(minutes=5)
        stale_doc = {
            "cache_key": custom_catalog_cache_key("mdblist", {"list_id": "42"}),
            "metas": [{"id": "kitsu:77", "name": "Cached Anime"}],
            "matched_count": 1,
            "total_count": 2,
            "expires_at": expired,
        }
        fake_col = MagicMock()
        fake_col.find_one.return_value = stale_doc
        fake_db = MagicMock()
        fake_db.get_collection.return_value = fake_col

        with patch("app.routes.catalog.custom.db", fake_db), patch.object(
            mdblist_api, "fetch_mdblist_items", new=AsyncMock(side_effect=mdblist_api.MdbListError("429", status=429, rate_limited=True))
        ):
            metas, matched, total = await fetch_custom_catalog_items("mdblist", {"list_id": "42"}, mdblist_api_key="k", owner_uid="u1")
        self.assertEqual(metas[0]["id"], "kitsu:77")
        self.assertEqual((matched, total), (1, 2))

    async def test_possible_cats_manifest_and_save_reorder(self):
        self.assertIn("custom_catalogs", _MANIFEST_CATALOG_FIELDS)
        app = create_app()
        saved = {}

        def fake_save(original, draft, form, edit_kitsu, migrated):
            from app.routes.ui.config_form import _catalog_form_changes

            changes = _catalog_form_changes(draft, form, edit_kitsu)
            saved.update(draft)
            saved.update(changes)
            return saved, 200

        pending_entries = [{"id": "pending_1", "kind": "anilist_search", "name": "Cozy", "params": {"genres": ["Fantasy"], "sort": "SCORE_DESC"}}]
        form_data = {
            "custom_catalogs_json": json.dumps(pending_entries),
            "sorted_catalogs": "anisync_trending,pending_1",
            "cat_anisync_trending": "on",
            "cat_pending_1": "on",
        }
        async with app.test_request_context("/configure", method="POST", headers={"Accept": "application/json"}):
            with patch("app.routes.ui.config_form._save_preferences", side_effect=fake_save), patch(
                "app.routes.ui.config_form.invalidate_user_watchlist_cache"
            ), patch(
                "app.routes.catalog.custom.fetch_custom_catalog_items", new=AsyncMock(return_value=([], 0, 0)),
            ), patch("app.services.stremio_catalog_push.request_push"):
                result = await handle_configure_form({"uid": "u1", "enable_discovery_catalogs": True}, form_data)
                new_id = result["custom_catalog_ids"]["pending_1"]
                loaded = dict(saved)
                posted = dict(form_data)
                posted["custom_catalogs_json"] = json.dumps([{**pending_entries[0], "id": new_id}])
                posted["sorted_catalogs"] = "anisync_trending," + new_id
                posted["cat_" + new_id] = posted.pop("cat_pending_1")
                second = await handle_configure_form(loaded, posted)
                self.assertEqual(second["custom_catalog_ids"], {})
                self.assertEqual(saved["custom_catalogs"][0]["id"], new_id)

        new_id = saved["custom_catalogs"][0]["id"]
        self.assertRegex(new_id, r"^anisync_custom_[0-9a-f]{8}$")
        self.assertIn(new_id, possible_cats_for_user(saved))
        self.assertIn(new_id, saved["catalogs"])
        self.assertEqual(saved["catalogs"][-1], new_id)

        with patch("app.routes.manifest.catalogs.get_kitsu_grant", return_value=None):
            manifest_ids = [c["id"] for c in filter_user_catalogs(saved)]
        self.assertIn(new_id, manifest_ids)

    async def test_preview_mdblist_reports_matched_of_total_and_blocks_guests(self):
        guest_body, guest_status = await preview_custom_catalog({"uid": "guest_1", "is_guest": True}, {"kind": "anilist_search", "params": {}})
        self.assertEqual(guest_status, 403)
        self.assertFalse(guest_body["ok"])

        with patch(
            "app.routes.catalog.custom.fetch_custom_catalog_items",
            new=AsyncMock(return_value=([{"id": "kitsu:1", "poster": "https://img/1.jpg"}], 1, 5)),
        ):
            body, status = await preview_custom_catalog(
                {"uid": "u1", "mdblist_api_key": "secret"},
                {"kind": "mdblist", "params": {"list_url": "12345"}},
            )
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(body["message"], "1 of 5 titles are anime and were added")
        self.assertEqual(body["posters"], ["https://img/1.jpg"])


CATALOG_ID = "anisync_custom_a1b2c3d4"
MDB_TARGET = {"list_id": "42"}


class TestImportedCatalogRows(unittest.IsolatedAsyncioTestCase):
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
