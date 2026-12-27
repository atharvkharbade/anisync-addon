import tests  # noqa: F401  isort: skip

import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import httpx

from app.api import kitsu as api
from app.factory import create_app
from app.routes.catalog.watchlist import kitsu as catalog
from app.routes.manifest.catalogs import filter_user_catalogs
from app.services import kitsu_service, progress_sync
from app.services.sync_result import TrackerResult
from config import Config

BASE = "https://kitsu.test/api/edge"
USER = {"uid": "kitsu-test", "kitsu_user_id": "55", "kitsu_link_id": "link"}
GRANT = {"_id": USER["uid"], "link_id": "link"}


def entry(entry_id="2", kitsu_id="10", **attributes):
    return {
        "type": "libraryEntries",
        "id": entry_id,
        "relationships": {"anime": {"data": {"type": "anime", "id": kitsu_id}}},
        "attributes": {"status": "current", "progress": 2, **attributes},
    }


def anime(kitsu_id="10", title="Example", **attributes):
    return {
        "type": "anime",
        "id": kitsu_id,
        "attributes": {
            "canonicalTitle": title,
            "posterImage": {"large": "https://media.kitsu.app/poster.jpg"},
            "subtype": "TV",
            "episodeCount": 12,
            **attributes,
        },
    }



def _listed(user):
    """Catalogs from the user's settings, without the always-on show-page link catalogs."""
    from app.routes.manifest.catalogs import SHOW_PAGE_CATALOG_IDS, filter_user_catalogs as _filter

    return [cat for cat in _filter(user) if cat["id"] not in SHOW_PAGE_CATALOG_IDS]

class TestAPI(unittest.IsolatedAsyncioTestCase):
    async def test_pagination_preserves_missing_relations_and_visible_r18(self):
        seen = []

        def upstream(request):
            seen.append(request)
            if len(seen) == 1:
                self.assertEqual(request.url.params["page[limit]"], "500")
                self.assertEqual(request.url.params["filter[status]"], "on_hold")
                self.assertIn("anime", request.url.params["fields[libraryEntries]"])
                return httpx.Response(
                    200,
                    json={
                        "data": [entry()],
                        "links": {"next": "?page%5Boffset%5D=500"},
                    },
                )
            self.assertEqual(request.url.params["page[offset]"], "500")
            return httpx.Response(
                200,
                json={
                    "data": [entry("3", "11")],
                    "included": [anime("11", ageRating="R18")],
                },
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
            with patch.object(api, "get_client", return_value=client), patch.object(Config, "KITSU_API_BASE", BASE):
                result = await api.get_library("bearer", "55", "on_hold")
        self.assertTrue(result.complete)
        self.assertEqual(result.entries[0]["kitsu_id"], "10")
        self.assertIsNone(result.entries[0]["anime"])
        self.assertEqual(result.entries[1]["anime"]["ageRating"], "R18")
        self.assertTrue(all(request.headers["authorization"] == "Bearer bearer" for request in seen))

    async def test_followup_origin_and_page_cap(self):
        for cross_origin, expected in ((True, 1), (False, 20)):
            with self.subTest(cross_origin=cross_origin):
                calls = []

                def upstream(request, calls=calls, cross_origin=cross_origin):
                    calls.append(request)
                    next_url = "https://different.test/library-entries" if cross_origin else f"?page[limit]=1&page[offset]={len(calls)}"
                    return httpx.Response(200, json={"data": [entry(str(len(calls)))], "links": {"next": next_url}})

                async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
                    with (
                        patch.object(api, "get_client", return_value=client),
                        patch.object(Config, "KITSU_API_BASE", BASE),
                        self.assertLogs("anisync.auth"),
                    ):
                        result = await api.get_library("bearer", "55")
                self.assertFalse(result.complete)
                self.assertEqual(len(calls), expected)
                self.assertEqual(len(result.entries), expected)

    async def test_only_confirmed_duplicate_is_special_and_write_headers_are_json_api(self):
        for detail, error in (
            ("Anime has already been taken", api.KitsuDuplicateEntryError),
            ("Progress cannot exceed length of media", api.KitsuAPIError),
        ):

            def upstream(request, detail=detail):
                self.assertEqual(request.headers["content-type"], api.JSON_API)
                self.assertIn(b'"type":"libraryEntries"', request.content)
                self.assertIn(b'"anime":{"data":{"type":"anime","id":"10"}}', request.content)
                return httpx.Response(422, json={"errors": [{"detail": detail}]})

            async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
                with patch.object(api, "get_client", return_value=client), patch.object(Config, "KITSU_API_BASE", BASE):
                    with self.assertRaises(error) as caught:
                        await api.create_entry("bearer", "55", "10", {"progress": 5})
            self.assertIs(type(caught.exception), error)


class TestSync(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        async def with_token(_uid, fn, **_kwargs):
            return await fn("bearer")

        for fixture in (
            patch.object(kitsu_service, "get_kitsu_grant", return_value=GRANT),
            patch.object(kitsu_service, "get_user", return_value=USER),
            patch.object(kitsu_service, "claim_kitsu_lease", return_value="owner"),
            patch.object(kitsu_service, "owns_kitsu_lease", return_value=True),
            patch.object(kitsu_service, "release_kitsu_lease"),
            patch.object(kitsu_service, "call_with_kitsu_token", side_effect=with_token),
        ):
            fixture.start()
            self.addCleanup(fixture.stop)

    def test_progress_transitions(self):
        changes = kitsu_service._progress_changes
        self.assertEqual(changes({"status": "current", "progress": 3}, 2, 12), {})
        self.assertEqual(changes({"status": "completed", "progress": 1}, 1, 1), {})
        self.assertEqual(changes({"status": "completed", "progress": 12}, 2, 12), {})
        for status in ("planned", "on_hold", "dropped"):
            attrs = changes({"status": status, "progress": 1}, 2, 12)
            self.assertEqual(attrs["status"], "current")
            self.assertIn("startedAt", attrs)
        attrs = changes({"status": "completed", "progress": 12}, 1, 12)
        self.assertEqual((attrs["status"], attrs["progress"], attrs["reconsuming"]), ("current", 1, True))
        attrs = changes({"status": "current", "progress": 11, "reconsuming": True, "reconsumeCount": 2}, 14, 12)
        self.assertEqual(
            (attrs["status"], attrs["progress"], attrs["reconsuming"], attrs["reconsumeCount"]),
            ("completed", 12, False, 3),
        )
        self.assertEqual(changes(None, 12, None)["status"], "current")

    async def test_filtered_duplicate_and_other_validation_error(self):
        for error, expected in (
            (api.KitsuDuplicateEntryError(422), "hidden entry"),
            (api.KitsuAPIError(422), "Kitsu API HTTP 422"),
        ):
            with (
                patch.object(api, "get_library_entry", AsyncMock(return_value=None)) as lookup,
                patch.object(api, "get_episode_count", AsyncMock(return_value=None)),
                patch.object(api, "create_entry", AsyncMock(side_effect=error)),
            ):
                result = await kitsu_service.sync_kitsu_result(USER, "10", 2, True)
            self.assertEqual(result.reason, expected)
            self.assertEqual(result.status, "skipped" if isinstance(error, api.KitsuDuplicateEntryError) else "fail")
            self.assertEqual(lookup.await_count, 2 if result.status == "skipped" else 1)

    async def test_duplicate_visible_is_updated_after_reread(self):
        found = {"id": "9", "status": "current", "progress": 1}
        with (
            patch.object(api, "get_library_entry", AsyncMock(side_effect=[None, found])),
            patch.object(api, "get_episode_count", AsyncMock(return_value=12)),
            patch.object(api, "create_entry", AsyncMock(side_effect=api.KitsuDuplicateEntryError(422))),
            patch.object(api, "update_entry", AsyncMock(return_value={"status": "current", "progress": 2})) as update,
        ):
            self.assertEqual((await kitsu_service.sync_kitsu_result(USER, "10", 2, True)).status, "ok")
        token, entry_id, attrs = update.await_args.args
        self.assertEqual((token, entry_id, attrs["progress"]), ("bearer", "9", 2))

    async def test_lease_owner_is_checked_before_mutation(self):
        with (
            patch.object(api, "get_library_entry", AsyncMock(return_value={"id": "9", "anime": {"episodeCount": 12}})),
            patch.object(api, "update_entry", AsyncMock()) as update,
            patch.object(kitsu_service, "owns_kitsu_lease", return_value=False),
        ):
            result = await kitsu_service.sync_kitsu_result(USER, "10", 2, True)
        self.assertEqual(result.reason, "link or lease changed")
        update.assert_not_awaited()

    async def test_dispatch_includes_kitsu_id_only_when_successful(self):
        with (
            patch.object(progress_sync, "get_kitsu_grant", return_value=GRANT),
            patch.object(progress_sync, "sync_kitsu", AsyncMock(return_value=TrackerResult("ok"))) as sync,
            patch("app.services.db.users_collection") as users,
            patch("app.services.db.update_user_watchlist_cache_progress") as invalidate,
        ):
            await progress_sync.sync_episode(
                USER, progress_sync.ResolvedIds("10", None, None, None), 2, content_type="series"
            )
            self.assertEqual(invalidate.call_args.kwargs["kitsu_id"], "10")
            self.assertEqual(users.update_one.call_args.args[0]["kitsu_link_id"], "link")
            self.assertEqual(users.update_one.call_args.args[1]["$set"]["last_sync.kitsu.last_ok_episode"], 2)
            result = await progress_sync.sync_episode(
                USER, progress_sync.ResolvedIds(None, "11", None, None), 2, content_type="series"
            )
            self.assertEqual(result["kitsu"].reason, "no ID mapping")
        sync.assert_awaited_once_with(USER, "10", 2, True)


class TestCatalogs(unittest.IsolatedAsyncioTestCase):
    async def test_partial_or_relinked_library_is_never_cached(self):
        database = MagicMock()
        cache = database.get_collection.return_value
        cache.find_one.return_value = None
        for complete, active, expected in ((False, "link", False), (True, "other-link", False), (True, "link", True)):
            cache.reset_mock()
            with (
                patch.object(catalog, "db", database),
                patch.object(catalog, "active_kitsu_link", return_value=active),
                patch.object(catalog, "get_user", return_value=USER),
                patch.object(
                    catalog, "call_with_kitsu_token", AsyncMock(return_value=api.LibraryResult([{"id": "1"}], complete))
                ),
            ):
                result = await catalog.get_cached_kitsu_library(USER, "link", "current")
            self.assertEqual(result.entries, [{"id": "1"}] if active == "link" else [])
            self.assertEqual(result.complete, complete and active == "link")
            self.assertEqual(cache.update_one.called, expected)
            self.assertEqual(cache.find_one.call_args.args[0]["kitsu_link_id"], "link")

    async def test_r18_visible_and_missing_anime_does_not_consume_page(self):
        entries = api._entries(
            {
                "data": [entry(), entry("3", "11"), entry("4", "12")],
                "included": [anime("11", "R18", ageRating="R18"), anime("12", "Second")],
            }
        )
        app = create_app()
        with (
            patch.object(catalog, "active_kitsu_link", return_value="link"),
            patch.object(catalog, "get_cached_kitsu_library", AsyncMock(return_value=api.LibraryResult(entries, True))),
            patch.object(catalog, "kitsu_link_is_current", return_value=True),
            patch.object(catalog, "format_catalog_metas_async", AsyncMock(side_effect=lambda metas, *_args: metas)),
            patch("app.services.english_titles.read_english_titles_cache", return_value={}),
        ):
            async with app.test_request_context("/test?limit=1"):
                response = await catalog.handle_kitsu_catalog(USER, USER["uid"], "anime", "kitsu_current", {})
        self.assertEqual((await response.get_json())["metas"][0]["id"], "kitsu:11")
        self.assertEqual(response.headers["Cache-Control"], "private, no-store")

    async def test_manifest_customization_and_standalone_visibility(self):
        user = {
            **USER,
            "combine_watchlists": True,
            "catalogs": ["comb_watching", "kitsu_completed", "kitsu_current"],
            "catalog_configs": {
                "kitsu_current": {"title": "My Kitsu", "shape": "landscape", "placement": "discover_only"}
            },
        }
        with patch("app.routes.manifest.catalogs.get_kitsu_grant", return_value=GRANT):
            catalogs = [cat for cat in _listed(user) if cat["id"] != "anisync_search"]
            self.assertEqual([cat["id"] for cat in catalogs], ["comb_watching"])
            standalone = {cat["id"]: cat for cat in _listed({**user, "combine_watchlists": False})}
            self.assertEqual(standalone["kitsu_current"]["name"], "My Kitsu")
            self.assertEqual(standalone["kitsu_current"]["showInHome"], False)
        with patch("app.routes.manifest.catalogs.get_kitsu_grant", return_value={**GRANT, "token_expired": True}):
            self.assertFalse(any(cat["id"].startswith("kitsu_") for cat in _listed(user)))
