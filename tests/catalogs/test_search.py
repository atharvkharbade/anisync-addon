import tests  # noqa: F401  isort: skip

import asyncio
import unittest
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import mongomock

from app.factory import create_app
from app.routes.catalog.search import handle_search_catalog


class TestSearchKitsuResolution(unittest.IsolatedAsyncioTestCase):
    @patch("app.routes.catalog.search.respond_with", new_callable=AsyncMock)
    @patch("app.routes.catalog.search.get_client")
    @patch("app.services.db.db")
    @patch("app.routes.catalog.search.kitsu_id_from_kitsu_mappings", new_callable=AsyncMock)
    @patch("app.routes.catalog.search.format_catalog_metas_async", new_callable=AsyncMock)
    async def test_search_fallback_resolves_via_kitsu_mappings(
        self,
        mock_format_metas,
        mock_kitsu_mappings,
        mock_db,
        mock_get_client,
        mock_respond_with,
    ):
        mock_respond_with.side_effect = lambda data, **kw: data
        mock_format_metas.side_effect = lambda metas, *args, **kwargs: metas
        mock_col = MagicMock()
        mock_col.find_one.return_value = None
        mock_col.find.return_value = []
        mock_db.get_collection.return_value = mock_col

        mock_client = MagicMock()
        # Call 1: Kitsu search returns empty
        resp_kitsu = MagicMock(status_code=200)
        resp_kitsu.json.return_value = {"data": []}

        # Call 2: AniList GQL fallback returns media with id 208025
        resp_anilist = MagicMock(status_code=200)
        resp_anilist.json.return_value = {
            "data": {
                "Page": {
                    "media": [
                        {
                            "id": 208025,
                            "idMal": None,
                            "title": {"english": "Dark Summoner", "userPreferred": "Dark Summoner"},
                            "format": "TV",
                        }
                    ]
                }
            }
        }
        mock_client.get = AsyncMock(return_value=resp_kitsu)
        mock_client.post = AsyncMock(return_value=resp_anilist)
        mock_get_client.return_value = mock_client

        mock_kitsu_mappings.return_value = "50990"

        res = await handle_search_catalog(
            user={"title_language": "english"},
            user_id="test_user",
            catalog_type="anime",
            catalog_id="search",
            filters={"search": "Dark Summoner"},
        )
        metas = res.get("metas", [])
        self.assertTrue(any(m["id"] == "kitsu:50990" for m in metas))
        mock_kitsu_mappings.assert_called_once_with("anilist", "208025", mal_id=None)

    @patch("app.routes.catalog.search.respond_with", new_callable=AsyncMock)
    @patch("app.routes.catalog.search.get_client")
    @patch("app.services.db.db")
    @patch("app.routes.catalog.search.kitsu_id_from_kitsu_mappings", new_callable=AsyncMock)
    @patch("app.routes.catalog.search.format_catalog_metas_async", new_callable=AsyncMock)
    async def test_search_fallback_caps_at_8_lookups(
        self,
        mock_format_metas,
        mock_kitsu_mappings,
        mock_db,
        mock_get_client,
        mock_respond_with,
    ):
        mock_respond_with.side_effect = lambda data, **kw: data
        mock_format_metas.side_effect = lambda metas, *args, **kwargs: metas
        mock_col = MagicMock()
        mock_col.find_one.return_value = None
        mock_col.find.return_value = []
        mock_db.get_collection.return_value = mock_col

        mock_client = MagicMock()
        resp_kitsu = MagicMock(status_code=200)
        resp_kitsu.json.return_value = {"data": []}

        # 15 media items from AniList fallback
        media_items = [
            {
                "id": i,
                "idMal": None,
                "title": {"english": f"Anime {i}"},
                "format": "TV",
            }
            for i in range(100, 115)
        ]
        resp_anilist = MagicMock(status_code=200)
        resp_anilist.json.return_value = {"data": {"Page": {"media": media_items}}}
        mock_client.get = AsyncMock(return_value=resp_kitsu)
        mock_client.post = AsyncMock(return_value=resp_anilist)
        mock_get_client.return_value = mock_client

        mock_kitsu_mappings.return_value = None

        await handle_search_catalog(
            user={"title_language": "english"},
            user_id="test_user",
            catalog_type="anime",
            catalog_id="search",
            filters={"search": "Batch Anime"},
        )
        self.assertLessEqual(mock_kitsu_mappings.call_count, 8)

    @patch("app.routes.catalog.search.respond_with", new_callable=AsyncMock)
    @patch("app.routes.catalog.search.get_client")
    @patch("app.services.db.db")
    @patch("app.routes.catalog.search.kitsu_id_from_kitsu_mappings", new_callable=AsyncMock)
    @patch("app.routes.catalog.search.format_catalog_metas_async", new_callable=AsyncMock)
    async def test_search_fallback_respects_2_5s_budget(
        self,
        mock_format_metas,
        mock_kitsu_mappings,
        mock_db,
        mock_get_client,
        mock_respond_with,
    ):
        mock_respond_with.side_effect = lambda data, **kw: data
        mock_format_metas.side_effect = lambda metas, *args, **kwargs: metas
        mock_col = MagicMock()
        mock_col.find_one.return_value = None
        mock_col.find.return_value = []
        mock_db.get_collection.return_value = mock_col

        mock_client = MagicMock()
        resp_kitsu = MagicMock(status_code=200)
        resp_kitsu.json.return_value = {"data": []}

        resp_anilist = MagicMock(status_code=200)
        resp_anilist.json.return_value = {
            "data": {
                "Page": {
                    "media": [
                        {
                            "id": 99999,
                            "idMal": None,
                            "title": {"english": "Hanging Search"},
                            "format": "TV",
                        }
                    ]
                }
            }
        }
        mock_client.get = AsyncMock(return_value=resp_kitsu)
        mock_client.post = AsyncMock(return_value=resp_anilist)
        mock_get_client.return_value = mock_client

        with patch("asyncio.wait_for", side_effect=asyncio.TimeoutError()):
            res = await handle_search_catalog(
                user={"title_language": "english"},
                user_id="test_user",
                catalog_type="anime",
                catalog_id="search",
                filters={"search": "Hanging Search"},
            )
            self.assertIn("metas", res)


class TestSearchUnmappedCards(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        # These cases are about dropping unmapped cards; keep the live Kitsu mapping lookup out of them.
        for target in ("app.routes.catalog.discovery.builder.kitsu_id_from_kitsu_mappings",
                       "app.routes.catalog.search.kitsu_id_from_kitsu_mappings"):
            p = patch(target, AsyncMock(return_value=None))
            p.start()
            self.addCleanup(p.stop)
        # The mocked db answers every query with the same rows, which the NSFW-ID check would read as "known R18".
        p = patch("app.routes.catalog.formatting.get_known_nsfw_kitsu_ids", return_value=set())
        p.start()
        self.addCleanup(p.stop)

    @patch("app.services.db.db")
    @patch("app.routes.catalog.search.get_client")
    @patch("app.routes.catalog.search.respond_with")
    async def test_search_fallback_drops_unmapped_cards(
        self, mock_respond_with, mock_get_client, mock_db
    ):
        # Kitsu search returns empty
        mock_kitsu_resp = MagicMock()
        mock_kitsu_resp.status_code = 200
        mock_kitsu_resp.json.return_value = {"data": []}

        # AniList fallback returns 2 items
        mock_al_resp = MagicMock()
        mock_al_resp.status_code = 200
        mock_al_resp.json.return_value = {
            "data": {
                "Page": {
                    "media": [
                        {"id": 101, "idMal": 201, "title": {"english": "Mapped Result"}},
                        {"id": 102, "idMal": 202, "title": {"english": "Unmapped Result"}},
                    ]
                }
            }
        }

        mock_client = AsyncMock()
        mock_client.get.return_value = mock_kitsu_resp
        mock_client.post.return_value = mock_al_resp
        mock_get_client.return_value = mock_client

        # DB search mock: only 101/201 maps to Kitsu 555
        mock_col = MagicMock()
        mock_col.find.return_value = [{"anilist_id": "101", "mal_id": "201", "kitsu_id": "555"}]
        mock_db.get_collection.return_value = mock_col

        mock_respond_with.side_effect = lambda data, **kwargs: data

        res = await handle_search_catalog(
            user={"title_language": "english"},
            user_id="test_uid",
            catalog_type="anime",
            catalog_id="kitsu_anime_search",
            filters={"search": "non latin query"},
        )

        metas = res.get("metas", [])
        self.assertEqual(len(metas), 1)
        self.assertEqual(metas[0]["id"], "kitsu:555")

    @patch("app.services.db.db")
    @patch("app.routes.catalog.search.get_client")
    @patch("app.routes.catalog.search.respond_with")
    async def test_search_fallback_all_unmapped_returns_empty(
        self, mock_respond_with, mock_get_client, mock_db
    ):
        mock_kitsu_resp = MagicMock()
        mock_kitsu_resp.status_code = 200
        mock_kitsu_resp.json.return_value = {"data": []}

        mock_al_resp = MagicMock()
        mock_al_resp.status_code = 200
        mock_al_resp.json.return_value = {
            "data": {
                "Page": {
                    "media": [
                        {"id": 102, "idMal": 202, "title": {"english": "Unmapped Result"}},
                    ]
                }
            }
        }

        mock_client = AsyncMock()
        mock_client.get.return_value = mock_kitsu_resp
        mock_client.post.return_value = mock_al_resp
        mock_get_client.return_value = mock_client

        mock_col = MagicMock()
        mock_col.find.return_value = []
        mock_db.get_collection.return_value = mock_col

        mock_respond_with.side_effect = lambda data, **kwargs: data

        res = await handle_search_catalog(
            user={"title_language": "english"},
            user_id="test_uid",
            catalog_type="anime",
            catalog_id="kitsu_anime_search",
            filters={"search": "non latin query"},
        )

        metas = res.get("metas", [])
        self.assertEqual(metas, [])


def _naive_utc_now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


class TestKitsuSearchGenres(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.app = create_app()
        self.db = mongomock.MongoClient()["anisync_b3"]

    @staticmethod
    def _kitsu_payload() -> dict:
        def _item(kid: str, title: str, cat_ids: list[str] | None) -> dict:
            entry = {
                "id": kid,
                "attributes": {
                    "canonicalTitle": title,
                    "titles": {"en": title},
                    "subtype": "TV",
                    "status": "finished",
                    "startDate": "2023-09-29",
                    "averageRating": "85.0",
                    "episodeCount": 12,
                },
            }
            if cat_ids is not None:
                entry["relationships"] = {
                    "categories": {"data": [{"type": "categories", "id": cid} for cid in cat_ids]}
                }
            return entry

        return {
            "data": [
                _item("1", "Cyber Ninja", ["10", "11", "12", "13", "14"]),
                _item("2", "Starlight Witch", ["15", "16", "17"]),
                _item("3", "Cozy Cafe", ["18", "19"]),
                _item("4", "Tag Only Show", ["13", "17"]),
                _item("5", "No Categories Show", None),
            ],
            "included": [
                {"id": "10", "type": "categories", "attributes": {"title": "Action"}},
                {"id": "11", "type": "categories", "attributes": {"title": "Science Fiction"}},
                {"id": "12", "type": "categories", "attributes": {"title": "Sci-Fi"}},
                {"id": "13", "type": "categories", "attributes": {"title": "Shounen"}},
                {"id": "14", "type": "categories", "attributes": {"title": "Demon"}},
                {"id": "15", "type": "categories", "attributes": {"title": "Magical Girl"}},
                {"id": "16", "type": "categories", "attributes": {"title": "Drama"}},
                {"id": "17", "type": "categories", "attributes": {"title": "Elf"}},
                {"id": "18", "type": "categories", "attributes": {"title": "Comedy"}},
                {"id": "19", "type": "categories", "attributes": {"title": "Slice of Life"}},
                {"id": "99", "type": "mappings", "attributes": {"title": "Horror"}},
            ],
        }

    async def test_kitsu_included_categories_mapped_to_anilist_genres(self):
        from app.routes.catalog.search import handle_search_catalog

        client = Mock(get=AsyncMock(return_value=Mock(status_code=200, json=Mock(return_value=self._kitsu_payload()))))
        with (
            patch("app.services.db.db", self.db),
            patch("app.routes.catalog.search.kitsu_login_enabled", return_value=False),
            patch("app.routes.catalog.search.get_client", return_value=client),
            patch("app.routes.catalog.search.format_catalog_metas_async", side_effect=lambda metas, *_: metas),
        ):
            async with self.app.test_request_context("/"):
                resp = await handle_search_catalog({}, "u", "series", "anisync_search", {"search": "frieren"})

        params = client.get.call_args.kwargs["params"]
        self.assertEqual(params.get("include"), "categories")
        self.assertEqual(params.get("fields[categories]"), "title")

        metas = (await resp.get_json())["metas"]
        by_id = {m["id"]: m["genres"] for m in metas}
        self.assertEqual(
            by_id,
            {
                "kitsu:1": ["Action", "Sci-Fi"],
                "kitsu:2": ["Mahou Shoujo", "Drama"],
                "kitsu:3": ["Comedy", "Slice of Life"],
                "kitsu:4": [],
                "kitsu:5": [],
            },
        )
        cached = self.db.get_collection("kitsu_search_cache").find_one({"query": "frieren", "offset": 0, "nsfw": False})
        self.assertIsNotNone(cached)
        self.assertEqual({m["id"]: m["genres"] for m in cached["metas"]}, by_id)

    async def test_hidden_genre_filters_out_kitsu_search_results(self):
        from app.routes.catalog.search import handle_search_catalog

        client = Mock(get=AsyncMock(return_value=Mock(status_code=200, json=Mock(return_value=self._kitsu_payload()))))
        with (
            patch("app.services.db.db", self.db),
            patch("app.routes.catalog.search.kitsu_login_enabled", return_value=False),
            patch("app.routes.catalog.search.get_client", return_value=client),
            patch("app.routes.catalog.search.format_catalog_metas_async", side_effect=lambda metas, *_: metas),
        ):
            async with self.app.test_request_context("/"):
                resp1 = await handle_search_catalog(
                    {"excluded_genres": ["Sci-Fi", "Mahou Shoujo"]},
                    "u1",
                    "series",
                    "anisync_search",
                    {"search": "frieren"},
                )
                resp2 = await handle_search_catalog(
                    {"excluded_genres": ["Comedy"]},
                    "u2",
                    "series",
                    "anisync_search",
                    {"search": "frieren"},
                )

        self.assertEqual([m["id"] for m in (await resp1.get_json())["metas"]], ["kitsu:3", "kitsu:4", "kitsu:5"])
        self.assertEqual(
            [m["id"] for m in (await resp2.get_json())["metas"]],
            ["kitsu:1", "kitsu:2", "kitsu:4", "kitsu:5"],
        )
        self.assertEqual(client.get.await_count, 1)

    async def test_legacy_cache_entry_without_genres_is_rejected_and_refetched(self):
        from app.routes.catalog.search import handle_search_catalog

        cache_col = self.db.get_collection("kitsu_search_cache")
        cache_col.insert_one(
            {
                "query": "frieren",
                "offset": 0,
                "nsfw": False,
                "expires_at": _naive_utc_now() + timedelta(hours=12),
                "metas": [
                    {
                        "id": "kitsu:999",
                        "type": "series",
                        "name": "Stale Cached Show",
                        "score": 8.0,
                        "year": 2023,
                        "date_val": 20230929,
                    }
                ],
            }
        )

        client = Mock(get=AsyncMock(return_value=Mock(status_code=200, json=Mock(return_value=self._kitsu_payload()))))
        with (
            patch("app.services.db.db", self.db),
            patch("app.routes.catalog.search.kitsu_login_enabled", return_value=False),
            patch("app.routes.catalog.search.get_client", return_value=client),
            patch("app.routes.catalog.search.format_catalog_metas_async", side_effect=lambda metas, *_: metas),
        ):
            async with self.app.test_request_context("/"):
                resp = await handle_search_catalog(
                    {"excluded_genres": ["Sci-Fi"]},
                    "u",
                    "series",
                    "anisync_search",
                    {"search": "frieren"},
                )

        self.assertEqual(client.get.await_count, 1)
        ids = [m["id"] for m in (await resp.get_json())["metas"]]
        self.assertNotIn("kitsu:999", ids)
        self.assertEqual(ids, ["kitsu:2", "kitsu:3", "kitsu:4", "kitsu:5"])

        refreshed = cache_col.find_one({"query": "frieren", "offset": 0, "nsfw": False})
        self.assertIsNotNone(refreshed)
        self.assertTrue(all(isinstance(m.get("genres"), list) for m in refreshed["metas"]))
        self.assertEqual(refreshed["metas"][0]["id"], "kitsu:1")
        self.assertEqual(refreshed["metas"][0]["genres"], ["Action", "Sci-Fi"])


class TestAnilistSearchTitles(unittest.TestCase):

    def test_anilist_search_fallback_title(self):
        """AniList search fallback should correctly resolve title from al_title instead of returning Unknown."""
        from app.routes.catalog.formatting import get_anilist_title
        al_title = {
            "english": "Attack on Titan",
            "romaji": "Shingeki no Kyojin",
            "userPreferred": "Shingeki no Kyojin",
            "native": "進撃の巨人",
        }
        title = get_anilist_title(al_title, "english")
        self.assertEqual(title, "Attack on Titan")
        title_romaji = get_anilist_title(al_title, "romaji")
        self.assertEqual(title_romaji, "Shingeki no Kyojin")


class TestBlankSearch(unittest.IsolatedAsyncioTestCase):

    async def test_whitespace_only_search_returns_empty_without_kitsu_or_cache(self):
        app = create_app()
        client = MagicMock(get=AsyncMock())
        mock_col = MagicMock()
        with (
            patch("app.services.db.db", MagicMock(get_collection=MagicMock(return_value=mock_col))),
            patch("app.routes.catalog.search.get_client", return_value=client),
        ):
            async with app.test_request_context("/"):
                resp = await handle_search_catalog({"uid": "u1"}, "u1", "series", "anisync_search", {"search": "   "})
                data = await resp.get_json()
        self.assertEqual(data, {"metas": []})
        client.get.assert_not_called()
        mock_col.find_one.assert_not_called()
        mock_col.update_one.assert_not_called()
