import tests  # noqa: F401  isort: skip

import unittest
from unittest.mock import patch, MagicMock
from app.routes.catalog.formatting import prefetch_simkl_cache_titles, get_simkl_display_title
from app.lib.meta_providers import enrich_catalog_metas_artwork

class TestRound2Item2Perf(unittest.TestCase):
    def test_prefetch_simkl_cache_titles_empty(self):
        self.assertEqual(prefetch_simkl_cache_titles([], "english"), {})
        self.assertEqual(prefetch_simkl_cache_titles([{"title": "Test"}], "romaji"), {})

    @patch("app.services.db.db.get_collection")
    def test_prefetch_simkl_cache_titles_bulk(self, mock_get_collection):
        mock_collections = {}
        def get_col(name):
            if name not in mock_collections:
                mock_collections[name] = MagicMock()
            return mock_collections[name]

        mock_get_collection.side_effect = get_col

        al_col = get_col("anilist_meta_cache")
        al_col.find.return_value = [
            {"anilist_id": 100, "data": {"title": {"english": "English Title AL"}}}
        ]
        kitsu_col = get_col("kitsu_meta_cache")
        kitsu_col.find.return_value = [
            {"kitsu_id": "300", "data": {"attributes": {"titles": {"en": "English Title Kitsu"}}}}
        ]
        id_col = get_col("id_cache")
        id_col.find.return_value = [
            {"mal_id": "200", "anilist_id": "100"}
        ]
        get_col("anilist_airing_cache").find.return_value = []

        shows = [
            {"ids": {"anilist": 100, "simkl": 1}},
            {"ids": {"kitsu": 300, "simkl": 2}},
            {"ids": {"mal": 200, "simkl": 3}},
        ]

        titles = prefetch_simkl_cache_titles(shows, "english")
        self.assertEqual(titles.get("al_100"), "English Title AL")
        self.assertEqual(titles.get("kitsu_300"), "English Title Kitsu")
        self.assertEqual(titles.get("mal_200"), "English Title AL")

        # Verify get_simkl_display_title uses prefetched_titles without db query
        t1 = get_simkl_display_title(shows[0], "english", prefetched_titles=titles)
        self.assertEqual(t1, "English Title AL")

    @patch("app.services.db.db")
    def test_enrich_catalog_metas_artwork_projections(self, mock_db):
        mock_db.anizp_meta_cache.find.return_value = [
            {"key": "al_1", "data": {"images": [{"coverType": "Fanart", "url": "https://img.jpg"}]}}
        ]
        mock_db.fanart_meta_cache.find.return_value = []
        mock_db.tvdb_meta_cache.find.return_value = []
        mock_db.cinemeta_meta_cache.find.return_value = []
        mock_db.kitsu_meta_cache.find.return_value = []

        metas = [{"id": "kitsu:1", "anilist_id": 1}]
        enrich_catalog_metas_artwork(metas)
        # Check projection was passed
        mock_db.anizp_meta_cache.find.assert_called_once()
        args, kwargs = mock_db.anizp_meta_cache.find.call_args
        self.assertIn("key", args[1])
        self.assertIn("data.images", args[1])
        self.assertEqual(metas[0].get("background"), "https://img.jpg")

if __name__ == "__main__":
    unittest.main()
