import tests  # noqa: F401  isort: skip

import hashlib
import unittest
from unittest.mock import AsyncMock, patch

from app.api import anilist as anilist_api
from app.api import kitsu as kitsu_api
from app.factory import create_app
from app.routes.catalog.watchlist.anilist import handle_anilist_catalog
from app.routes.catalog.watchlist.kitsu import handle_kitsu_catalog
from app.routes.ui.config_form import possible_cats_for_user



def _listed(user):
    """Catalogs from the user's settings, without the always-on show-page link catalogs."""
    from app.routes.manifest.catalogs import SHOW_PAGE_CATALOG_IDS, filter_user_catalogs as _filter

    return [cat for cat in _filter(user) if cat["id"] not in SHOW_PAGE_CATALOG_IDS]

class Phase9AExtraListsTest(unittest.IsolatedAsyncioTestCase):
    def test_custom_list_key_stability(self):
        key1 = anilist_api.anilist_custom_list_key("Comfort Shows")
        key2 = anilist_api.anilist_custom_list_key("Comfort Shows")
        key3 = anilist_api.anilist_custom_list_key("Mecha Classics")
        self.assertEqual(key1, key2)
        self.assertEqual(len(key1), 10)
        self.assertEqual(key1, hashlib.sha1(b"Comfort Shows").hexdigest()[:10])
        self.assertNotEqual(key1, key3)

    def test_default_off_when_catalogs_is_none(self):
        user = {
            "uid": "u1",
            "enable_catalogs": True,
            "anilist_token": "tok",
            "anilist_enabled": True,
            "anilist_custom_lists": [{"key": "0123456789", "name": "Cozy"}],
            "catalogs": None,
        }
        with patch("app.routes.manifest.catalogs.get_kitsu_grant", return_value={"token_expired": False}):
            cats = _listed(user)
        ids = [c["id"] for c in cats]
        self.assertIn("anilist_watching", ids)
        self.assertIn("kitsu_current", ids)
        self.assertNotIn("anilist_favourites", ids)
        self.assertNotIn("kitsu_favourites", ids)
        self.assertNotIn("anilist_custom_0123456789", ids)

    def test_visibility_disconnected_expired_disabled_and_combined(self):
        key = anilist_api.anilist_custom_list_key("Cozy")
        cid = f"anilist_custom_{key}"
        base = {
            "uid": "u1",
            "enable_catalogs": True,
            "enable_search": False,
            "anilist_token": "tok",
            "anilist_enabled": True,
            "anilist_custom_lists": [{"key": key, "name": "Cozy"}],
            "catalogs": ["anilist_favourites", cid, "kitsu_favourites"],
        }

        with patch("app.routes.manifest.catalogs.get_kitsu_grant", return_value={"token_expired": False}):
            ids = [c["id"] for c in _listed(base)]
            self.assertEqual(ids, ["anilist_favourites", cid, "kitsu_favourites"])

            # Only status rows are replaced by Combine.
            combined = {**base, "combine_watchlists": True, "mal_access_token": "m", "mal_enabled": True}
            combined["catalogs"] = [*ids, "anilist_watching", "kitsu_current", "comb_watching"]
            self.assertEqual([c["id"] for c in _listed(combined)], [*ids, "comb_watching"])
            self.assertEqual([c["id"] for c in _listed({**combined, "anilist_enabled": False})],
                             ["kitsu_favourites", "comb_watching"])
            self.assertEqual(_listed({**combined, "enable_catalogs": False}), [])

            # Expired AniList token hides AniList extra lists
            expired = {**base, "anilist_token_expired": True}
            self.assertEqual([c["id"] for c in _listed(expired)], ["kitsu_favourites"])

            # Disabled AniList hides AniList extra lists
            disabled = {**base, "anilist_enabled": False}
            self.assertEqual([c["id"] for c in _listed(disabled)], ["kitsu_favourites"])

        # Expired Kitsu hides kitsu_favourites
        with patch("app.routes.manifest.catalogs.get_kitsu_grant", return_value={"token_expired": True}):
            self.assertEqual([c["id"] for c in _listed(base)], ["anilist_favourites", cid])

    def test_missing_custom_list_omitted_from_manifest_and_possible_cats(self):
        key = anilist_api.anilist_custom_list_key("Gone List")
        cid = f"anilist_custom_{key}"
        user = {
            "uid": "u1",
            "enable_catalogs": True,
            "enable_search": False,
            "anilist_token": "tok",
            "anilist_enabled": True,
            "anilist_custom_lists": [],
            "catalogs": [cid],
            "catalog_configs": {cid: {"shape": "landscape", "title": "My Gone List"}},
        }
        with patch("app.routes.manifest.catalogs.get_kitsu_grant", return_value=None):
            self.assertEqual(_listed(user), [])
        # Saved config remains untouched on the user dict
        self.assertEqual(user["catalog_configs"][cid]["shape"], "landscape")
        self.assertNotIn(cid, possible_cats_for_user(user))

        user["anilist_custom_lists"] = [{"key": key, "name": "Gone List"}]
        self.assertIn(cid, possible_cats_for_user(user))

    async def test_anilist_favourites_pagination_and_cap(self):
        calls = []

        async def fake_gql(token, query, variables=None, **kwargs):
            page = (variables or {}).get("page", 1)
            calls.append(page)
            start = (page - 1) * 50 + 1
            nodes = [{"id": i, "title": {"english": f"Show {i}"}} for i in range(start, start + 50)]
            return {
                "data": {
                    "User": {
                        "favourites": {
                            "anime": {
                                "pageInfo": {"hasNextPage": page < 15},
                                "nodes": nodes,
                            }
                        }
                    }
                }
            }

        with patch.object(anilist_api, "_gql", side_effect=fake_gql):
            result = await anilist_api.get_user_favourites("tok", 42, max_items=500)
        self.assertEqual(len(result), 500)
        self.assertEqual(len(calls), 10)

    async def test_kitsu_favourites_pagination_and_cap(self):
        calls = []

        async def fake_edge(method, url, token=None, *, params=None, data=None):
            page = len(calls) + 1
            calls.append((url, params))
            start = (page - 1) * 20 + 1
            items = [
                {"id": f"fav-{i}", "relationships": {"item": {"data": {"id": str(i)}}}, "attributes": {}}
                for i in range(start, start + 20)
            ]
            included = [
                {"id": str(i), "type": "anime", "attributes": {"canonicalTitle": f"Kitsu {i}"}}
                for i in range(start, start + 20)
            ]
            next_link = f"https://kitsu.io/api/edge/users/9/favorites?page[offset]={page * 20}" if page < 5 else None
            return {"data": items, "included": included, "links": {"next": next_link} if next_link else {}}

        with patch.object(kitsu_api, "_edge", side_effect=fake_edge), patch.object(
            kitsu_api.Config, "KITSU_API_BASE", "https://kitsu.io/api/edge"
        ):
            res = await kitsu_api.get_favorites("tok", "9", max_items=50)
        self.assertTrue(res.complete)
        self.assertEqual(len(res.entries), 50)
        self.assertEqual(len(calls), 3)

    async def test_combined_anilist_extras_fetch_only_when_selected(self):
        app = create_app()
        user = dict(anilist_token="fixture", anilist_id="123", combine_watchlists=True)
        for cid, loader in (("anilist_favourites", "get_cached_anilist_favourites"),
                            ("anilist_custom_deadbeef00", "get_cached_anilist_custom_lists")):
            async with app.test_request_context(f"/u1/catalog/anime/{cid}.json"):
                with patch(f"app.routes.catalog.watchlist.anilist.{loader}", new=AsyncMock(return_value=[])) as fetch:
                    await handle_anilist_catalog(user, "u1", "anime", cid, {})
                    fetch.assert_not_awaited()
                    await handle_anilist_catalog({**user, "catalogs": [cid]}, "u1", "anime", cid, {})
                    fetch.assert_awaited_once()

    async def test_anilist_missing_custom_list_serves_empty_metas(self):
        app = create_app()
        user = {
            "uid": "u1",
            "anilist_token": "tok",
            "anilist_enabled": True,
            "anilist_id": "123",
            "catalogs": ["anilist_custom_deadbeef00"],
        }
        async with app.test_request_context("/u1/catalog/anime/anilist_custom_deadbeef00.json"):
            with patch(
                "app.routes.catalog.watchlist.anilist.get_cached_anilist_custom_lists",
                new=AsyncMock(return_value=[{"name": "Other List", "isCustomList": True, "entries": []}]),
            ):
                resp = await handle_anilist_catalog(user, "u1", "anime", "anilist_custom_deadbeef00", {})
                body = await resp.get_json()
        self.assertEqual(body, {"metas": []})

    async def test_kitsu_favourites_handler_serves_metas(self):
        app = create_app()
        user = {
            "uid": "u1",
            "enable_catalogs": True,
            "kitsu_enabled": True,
            "kitsu_user_id": "9",
            "combine_watchlists": True,
            "catalogs": ["kitsu_favourites"],
        }
        sample = kitsu_api.LibraryResult(
            [{"id": "f1", "kitsu_id": "101", "anime": {"canonicalTitle": "Frieren", "subtype": "TV", "posterImage": {"large": "https://img/f.jpg"}}}],
            complete=True,
        )
        async with app.test_request_context("/u1/catalog/anime/kitsu_favourites.json"):
            with patch("app.routes.catalog.watchlist.kitsu.active_kitsu_link", return_value="link1"), patch(
                "app.routes.catalog.watchlist.kitsu.get_cached_kitsu_favorites", new=AsyncMock(return_value=sample)
            ), patch("app.routes.catalog.watchlist.kitsu.kitsu_link_is_current", return_value=True), patch(
                "app.routes.catalog.watchlist.kitsu.apply_catalog_dub_filter", new=AsyncMock(side_effect=lambda m, u, c: m)
            ), patch(
                "app.routes.catalog.watchlist.kitsu.format_catalog_metas_async", new=AsyncMock(side_effect=lambda m, u, t, c: m)
            ):
                resp = await handle_kitsu_catalog(user, "u1", "anime", "kitsu_favourites", {})
                body = await resp.get_json()
        self.assertEqual(len(body["metas"]), 1)
        self.assertEqual(body["metas"][0]["id"], "kitsu:101")
        self.assertEqual(body["metas"][0]["name"], "Frieren")


if __name__ == "__main__":
    unittest.main()
