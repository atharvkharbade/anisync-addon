import tests  # noqa: F401  isort: skip

import unittest
from unittest.mock import AsyncMock, Mock, patch

import httpx
import mongomock

from app.api import mal
from app.services.db import install_links as links


class InstallDeliverySettled(unittest.TestCase):
    def setUp(self):
        self.users = mongomock.MongoClient().db.users

    def test_direct_install_clears_reinstall_notice(self):
        self.users.insert_one({"uid": "1", links.DELIVERY: {
            "stremio": {"status": "pending", "job_id": "j", "due_at": 1, "attempts": 2},
            "nuvio": {"status": "needs_reinstall"},
        }})
        with patch.object(links, "users_collection", self.users):
            links.mark_install_delivered("1", "stremio")
            links.mark_install_delivered("1", "nuvio")
        delivery = self.users.find_one({"uid": "1"})[links.DELIVERY]
        self.assertEqual(delivery["stremio"], {"status": "updated"})
        self.assertEqual(delivery["nuvio"], {"status": "updated"})

    def test_install_without_a_reset_adds_nothing(self):
        self.users.insert_one({"uid": "2"})
        with patch.object(links, "users_collection", self.users):
            links.mark_install_delivered("2", "stremio")
        self.assertNotIn(links.DELIVERY, self.users.find_one({"uid": "2"}))

    def test_not_connected_stays(self):
        self.users.insert_one({"uid": "3", links.DELIVERY: {"nuvio": {"status": "not_connected"}}})
        with patch.object(links, "users_collection", self.users):
            links.mark_install_delivered("3", "nuvio")
        self.assertEqual(self.users.find_one({"uid": "3"})[links.DELIVERY]["nuvio"]["status"], "not_connected")


def _response(status, body=None):
    return httpx.Response(status, json=body or {}, request=httpx.Request("POST", "https://mal.example"))


class MalSingleUseRetry(unittest.IsolatedAsyncioTestCase):
    async def _run(self, effects, **kwargs):
        client = Mock(request=AsyncMock(side_effect=effects))
        with patch.object(mal, "get_client", return_value=client), patch.object(mal.asyncio, "sleep", AsyncMock()):
            try:
                return await mal._request("POST", "https://mal.example", **kwargs), client.request.await_count
            except Exception as error:
                return error, client.request.await_count

    async def test_refresh_is_not_resent_after_read_error(self):
        result, calls = await self._run([httpx.ReadTimeout("slow"), _response(200, {"ok": 1})], single_use=True)
        self.assertIsInstance(result, httpx.ReadTimeout)
        self.assertEqual(calls, 1)

    async def test_refresh_is_not_resent_after_server_error(self):
        result, calls = await self._run([_response(502), _response(200, {"ok": 1})], single_use=True)
        self.assertIsInstance(result, Exception)
        self.assertEqual(calls, 1)

    async def test_refresh_retries_when_never_sent(self):
        result, calls = await self._run([httpx.ConnectError("down"), _response(429), _response(200, {"ok": 1})], single_use=True)
        self.assertEqual(result, {"ok": 1})
        self.assertEqual(calls, 3)

    async def test_reads_still_retry_server_errors(self):
        result, calls = await self._run([httpx.ReadTimeout("slow"), _response(503), _response(200, {"ok": 1})])
        self.assertEqual(result, {"ok": 1})
        self.assertEqual(calls, 3)


class HideFiltersOnRecommendationRows(unittest.TestCase):
    def test_tags_genres_and_words_are_matched(self):
        from app.routes.catalog.sorting.content_filters import excluded_by_user
        user = {"excluded_tags": ["Gambling"], "excluded_genres": ["Romance"], "excluded_keywords": ["Bleach"]}
        self.assertTrue(excluded_by_user({"name": "Kakegurui", "tags": ["Gambling"]}, user))
        self.assertTrue(excluded_by_user({"name": "Honey Lemon Soda", "genres": ["Romance"]}, user))
        self.assertTrue(excluded_by_user({"name": "x", "title_obj": {"english": "Bleach: TYBW"}}, user))
        self.assertFalse(excluded_by_user({"name": "Frieren", "genres": ["Fantasy"], "tags": ["Magic"]}, user))
        self.assertFalse(excluded_by_user({"name": "Kakegurui", "tags": ["Gambling"]}, {}))

    def test_candidates_carry_ranked_tags(self):
        from app.services.recommendations.pipeline.candidates import prepared_items
        media = {
            "id": 1, "idMal": 2, "title": {"english": "Kakegurui"}, "format": "TV", "isAdult": False,
            "tags": [{"name": "Gambling", "rank": 90}, {"name": "Minor", "rank": 10}],
        }
        row = {"source": "anilist", "anilist_id": 1, "mal_id": 2, "media": media, "votes": 3}
        with patch("app.services.recommendations.pipeline.candidates._unique_candidates", return_value=[row]):
            item = prepared_items([row], {1: media}, {}, {})[0]
        self.assertEqual(item["tags"], ["Gambling"])

    def test_pinned_row_left_too_short_is_replaced(self):
        from app.services.recommendations import slots
        row = {"seed_anilist_id": "5", "items": [{"id": "a"}] * 7, "assigned_at": 0}
        current = {"uid": "1", "lease_owner": "o", "slot_map": {"anisync_item_1": row}}
        collection = Mock(find_one=Mock(return_value=current))
        history = {"x": {"anilist_id": "5", "status": "watching"}}
        short = {"seed_anilist_id": "5", "items": [{"id": "a"}] * 2}
        with (
            patch.object(slots, "recommendations_cache_collection", collection),
            patch.object(slots, "publish_recommendations", return_value=True),
        ):
            write = slots.publish_slot_snapshot("1", "o", {}, history, [], [short])
        self.assertTrue(write["slot_map"]["anisync_item_1"]["invalid"])


class MalCastNames(unittest.TestCase):
    def test_family_comma_given_is_flipped(self):
        from app.services.show_details import _given_first
        self.assertEqual(_given_first("Morita, Masakazu"), "Masakazu Morita")
        self.assertEqual(_given_first("Mamoru Miyano"), "Mamoru Miyano")
        self.assertEqual(_given_first("Kana"), "Kana")
        self.assertEqual(_given_first(None), "")


if __name__ == "__main__":
    unittest.main()


class ThemeRowsFollowFiltersTests(unittest.IsolatedAsyncioTestCase):
    async def test_short_or_excluded_pin_is_swapped_for_a_theme_that_fills(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from datetime import UTC, datetime
        from app.services.recommendations import themes
        from app.services.recommendations.pipeline import theme_rows

        profile = {("genre", "Comedy"): 0.6, ("genre", "Drama"): 0.5, ("tag", "Philosophy"): 0.6, ("tag", "School"): 0.5}
        prepared = SimpleNamespace(profile=profile, features={})
        pinned = {
            "kind": "core", "genre": "Comedy", "tag": "Philosophy", "title": "Philosophy Comedy", "source": "auto",
            "assigned_at": datetime(2025, 1, 1, tzinfo=UTC), "items": [{"id": "anilist:1", "name": "A"}],
        }
        user = {"uid": "u", "enable_recommendations": True, "rec_theme_rows": 1, "catalogs": [themes.THEME_IDS[0]],
                "rec_excluded_series_genres": ["Comedy"]}
        self.assertFalse(themes.theme_allowed(pinned, user))
        full = [{"id": f"anilist:{i}", "name": f"T{i}"} for i in range(10, 18)]

        async def fill(row, *_):
            self.assertNotEqual(row["genre"], "Comedy")
            return full

        with patch.object(theme_rows, "_fill_theme", side_effect=fill):
            rows = await theme_rows.refresh_theme_rows(
                user, {themes.THEME_IDS[0]: pinned}, {}, (set(), set(), set(), set()), prepared, []
            )
        row = rows[themes.THEME_IDS[0]]
        self.assertEqual(row["genre"], "Drama")
        self.assertEqual(len(row["items"]), theme_rows.MIN_THEME_ITEMS)

    async def test_pin_is_kept_when_no_replacement_fills(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, patch
        from datetime import UTC, datetime
        from app.services.recommendations import themes
        from app.services.recommendations.pipeline import theme_rows

        pinned = {"kind": "core", "genre": "Drama", "tag": "School", "title": "School Drama", "source": "auto",
                  "assigned_at": datetime(2025, 1, 1, tzinfo=UTC), "items": []}
        user = {"uid": "u", "enable_recommendations": True, "rec_theme_rows": 1, "catalogs": [themes.THEME_IDS[0]]}
        prepared = SimpleNamespace(profile={("genre", "Drama"): 0.5, ("tag", "School"): 0.5, ("tag", "Music"): 0.4},
                                   features={})
        short = [{"id": "anilist:1", "name": "A"}]
        with patch.object(theme_rows, "_fill_theme", AsyncMock(return_value=short)):
            rows = await theme_rows.refresh_theme_rows(
                user, {themes.THEME_IDS[0]: pinned}, {}, (set(), set(), set(), set()), prepared, []
            )
        self.assertEqual(rows[themes.THEME_IDS[0]]["title"], "School Drama")
        self.assertEqual(rows[themes.THEME_IDS[0]]["items"], short)


class ShownInCatalogsTests(unittest.TestCase):
    def test_matches_hide_filters_before_serving(self):
        from datetime import date
        from app.routes.catalog.sorting.content_filters import shown_in_catalogs

        today = date(2026, 12, 13)
        romance = {"name": "A", "genres": ["Romance"], "type": "series", "status": "FINISHED"}
        upcoming = {"name": "B", "genres": ["Action"], "type": "series", "status": "NOT_YET_RELEASED"}
        movie = {"name": "C", "genres": ["Action"], "type": "movie", "status": "NOT_YET_RELEASED"}
        self.assertTrue(shown_in_catalogs(romance, {}, today))
        self.assertFalse(shown_in_catalogs(romance, {"excluded_genres": ["Romance"]}, today))
        self.assertTrue(shown_in_catalogs(upcoming, {"hide_unreleased_movies_catalogs": True}, today))
        self.assertFalse(shown_in_catalogs(upcoming, {"hide_unreleased_series_catalogs": True}, today))
        self.assertFalse(shown_in_catalogs(movie, {"hide_unreleased_movies_catalogs": True}, today))

    def test_unreleased_catalog_flags_trigger_a_rebuild(self):
        from app.services.recommendations.cache import REBUILD_PREFERENCES

        self.assertIn("hide_unreleased_series_catalogs", REBUILD_PREFERENCES)
        self.assertIn("hide_unreleased_movies_catalogs", REBUILD_PREFERENCES)
