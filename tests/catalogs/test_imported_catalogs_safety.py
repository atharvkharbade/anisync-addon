import tests  # noqa: F401  isort: skip

import datetime
import unittest
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import httpx

from app.api import anilist, mal, mdblist
from app.factory import create_app
from app.lib.log import redact
from app.routes.catalog import custom
from app.routes.ui import config_form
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


class TestImportedCatalogSafety(unittest.IsolatedAsyncioTestCase):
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
