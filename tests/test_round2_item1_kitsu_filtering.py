import tests  # noqa: F401  isort: skip

import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from app.routes.catalog.discovery.builder import update_discovery_catalogs_cache
from app.routes.catalog.search import handle_search_catalog


class TestKitsuCardFiltering(unittest.IsolatedAsyncioTestCase):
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

    @patch("app.routes.catalog.discovery.builder.db")
    @patch("app.routes.catalog.discovery.builder.anilist_api._gql")
    @patch("app.routes.catalog.discovery.builder.fetch_supplemental_discovery_data")
    @patch("app.routes.catalog.discovery.builder.bulk_resolve_to_kitsu")
    async def test_builder_drops_unmapped_cards(
        self, mock_bulk_resolve, mock_supp, mock_gql, mock_db
    ):
        mock_gql.return_value = {
            "data": {
                "trending": {
                    "media": [
                        {"id": 1, "idMal": 10, "title": {"english": "Mapped Show"}},
                        {"id": 2, "idMal": 20, "title": {"english": "Unmapped Show"}},
                    ]
                }
            }
        }
        mock_supp.return_value = {
            "jikan_pop": [],
            "jikan_airing": [
                {"mal_id": 10, "title": "Mapped Show Jikan"},
                {"mal_id": 999, "title": "Unmapped Show Jikan"},
            ],
            "jikan_top": [],
            "jikan_movies": [],
            "jikan_season_now": [],
            "jikan_schedule": [],
            "jikan_fav": [],
            "kitsu_pop": [],
            "kitsu_rating": [],
            "kitsu_airing": [],
            "kitsu_season": [],
            "kitsu_movie": [],
        }
        mock_bulk_resolve.return_value = {
            "anilist:1": "100",
            "mal:10": "100",
        }

        mock_col = MagicMock()
        mock_db.get_collection.return_value = mock_col

        result = await update_discovery_catalogs_cache()
        trending_metas = result.get("anisync_trending", [])

        self.assertTrue(len(trending_metas) > 0)
        for m in trending_metas:
            self.assertTrue(m["id"].startswith("kitsu:"), f"Expected kitsu: id but got {m['id']}")
            self.assertFalse(m["id"].startswith("mal:"))
            self.assertFalse(m["id"].startswith("anilist:"))

        stremio_ids = [m["id"] for m in trending_metas]
        self.assertEqual(stremio_ids, ["kitsu:100"])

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


if __name__ == "__main__":
    unittest.main()
