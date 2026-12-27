import tests  # noqa: F401  isort: skip

import datetime
import json
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from app.api import mdblist as mdblist_api
from app.factory import create_app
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
from app.routes.manifest.catalogs import filter_user_catalogs
from app.routes.ui.config_form import _MANIFEST_CATALOG_FIELDS, handle_configure_form, possible_cats_for_user


class Phase9BCustomCatalogsTest(unittest.IsolatedAsyncioTestCase):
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


if __name__ == "__main__":
    unittest.main()
