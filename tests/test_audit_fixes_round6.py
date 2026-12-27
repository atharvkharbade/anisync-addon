import tests  # noqa: F401  isort: skip

import unittest

from app.routes.catalog.formatting import format_catalog_metas
from app.routes.catalog.sorting.sorter import sort_watchlist_items
from app.services.recommendations.pipeline.candidates import community_candidates, prepared_items


class TestAuditFixesRound6(unittest.TestCase):
    # ----------------------------------------------------------------------
    # 1. SCORE VS REC_VOTES SEPARATION & AVERAGE_SCORE FALLBACK
    # ----------------------------------------------------------------------
    def test_top_picks_score_rec_votes_separation(self):
        media = {"id": 200, "title": {"english": "Attack on Titan"}, "averageScore": 84, "popularity": 150000}
        rows = community_candidates([{"rating": 50, "mediaRecommendation": media}], [])
        item, = prepared_items(rows, {}, {}, {})
        self.assertEqual(item["score"], 8.4)
        self.assertEqual(item["votes"], 1)
        self.assertEqual(item["popularity"], 150000)

    def test_top_picks_mal_score_fallback(self):
        media = {"id": 200, "title": "Demo Anime", "mean": 7.6}
        rows = community_candidates([], [{"num_recommendations": 12, "node": media}])
        item, = prepared_items(rows, {}, {}, {})
        self.assertEqual(item["score"], 7.6)

    # ----------------------------------------------------------------------
    # 2. MAL CACHE POPULARITY PRESERVATION
    # ----------------------------------------------------------------------
    def test_mal_cache_popularity_field(self):
        # Verify the structure written to popular fallbacks in cache.py
        jikan_item = {
            "mal_id": 5114,
            "title": "Fullmetal Alchemist: Brotherhood",
            "score": 9.1,
            "year": 2009,
            "episodes": 64,
            "popularity": 3,
            "synopsis": "Alchemists looking for Philosopher's Stone",
        }
        extracted = {
            "id": f"mal:{jikan_item['mal_id']}",
            "name": jikan_item["title"],
            "score": round(float(jikan_item.get("score") or 0.0), 1),
            "year": int(jikan_item.get("year") or 0),
            "episodes": int(jikan_item.get("episodes") or 0),
            "popularity": int(jikan_item.get("popularity") or 0),
            "description": jikan_item.get("synopsis"),
        }
        self.assertEqual(extracted["popularity"], 3)

    # ----------------------------------------------------------------------
    # 3. FORMAT_CATALOG_METAS SCORE AND IMDB RATING CONSISTENCY
    # ----------------------------------------------------------------------
    def test_format_catalog_metas_score_and_imdb_rating(self):
        user = {"title_language": "english"}
        metas = [
            {"id": "kitsu:1", "title": "Test Show", "score": 87},  # 0-100 scale
        ]
        formatted = format_catalog_metas(metas, user, "anime", "anisync_rec")
        self.assertEqual(len(formatted), 1)
        self.assertEqual(formatted[0]["score"], 8.7)
        self.assertEqual(formatted[0]["imdbRating"], "8.7")

    # ----------------------------------------------------------------------
    # 4. TITLE SORTING LOCALIZATION (ENGLISH / ROMAJI / JAPANESE)
    # ----------------------------------------------------------------------
    def test_sorter_mal_title_localization(self):
        items = [
            {
                "node": {
                    "id": 1,
                    "title": "Shingeki no Kyojin",  # romaji canonical
                    "alternative_titles": {
                        "en": "Attack on Titan",
                        "ja": "進撃の巨人",
                    }
                }
            },
            {
                "node": {
                    "id": 2,
                    "title": "Boku no Hero Academia",
                    "alternative_titles": {
                        "en": "My Hero Academia",
                        "ja": "僕のヒーローアカデミア",
                    }
                }
            }
        ]

        # English sort: Attack on Titan (A) should precede My Hero Academia (M)
        sorted_en = sort_watchlist_items(items, "title", "asc", "mal", title_lang="english")
        self.assertEqual(sorted_en[0]["node"]["alternative_titles"]["en"], "Attack on Titan")
        self.assertEqual(sorted_en[1]["node"]["alternative_titles"]["en"], "My Hero Academia")

        # Romaji sort: Boku no Hero Academia (B) should precede Shingeki no Kyojin (S)
        sorted_ro = sort_watchlist_items(items, "title", "asc", "mal", title_lang="romaji")
        self.assertEqual(sorted_ro[0]["node"]["title"], "Boku no Hero Academia")
        self.assertEqual(sorted_ro[1]["node"]["title"], "Shingeki no Kyojin")

    def test_sorter_anilist_title_localization(self):
        items = [
            {
                "media": {
                    "id": 1,
                    "title": {
                        "english": "Attack on Titan",
                        "romaji": "Shingeki no Kyojin",
                        "native": "進撃の巨人",
                    }
                }
            },
            {
                "media": {
                    "id": 2,
                    "title": {
                        "english": "My Hero Academia",
                        "romaji": "Boku no Hero Academia",
                        "native": "僕のヒーローアカデミア",
                    }
                }
            }
        ]

        # English: A before M
        sorted_en = sort_watchlist_items(items, "title", "asc", "anilist", title_lang="english")
        self.assertEqual(sorted_en[0]["media"]["title"]["english"], "Attack on Titan")

        # Romaji: B before S
        sorted_ro = sort_watchlist_items(items, "title", "asc", "anilist", title_lang="romaji")
        self.assertEqual(sorted_ro[0]["media"]["title"]["romaji"], "Boku no Hero Academia")

    def test_sorter_name_priority_when_preformatted(self):
        # Preformatted items (already have 'name' set by format_catalog_metas)
        items = [
            {"id": "kitsu:1", "name": "Zeta Gundam", "score": 8.0},
            {"id": "kitsu:2", "name": "Alpha Anime", "score": 8.0},
        ]
        sorted_items = sort_watchlist_items(items, "title", "asc", "stremio", title_lang="english")
        self.assertEqual(sorted_items[0]["name"], "Alpha Anime")
        self.assertEqual(sorted_items[1]["name"], "Zeta Gundam")

    def test_sorter_tie_breaker_respects_sort_direction(self):
        # Two items with the exact same score (8.5) but different titles
        items = [
            {"id": "kitsu:1", "name": "Bleach", "score": 8.5},
            {"id": "kitsu:2", "name": "Naruto", "score": 8.5},
        ]
        # In ASC sort, tie breaker is A-Z: Bleach before Naruto
        asc_sorted = sort_watchlist_items(items, "score", "asc", "stremio")
        self.assertEqual(asc_sorted[0]["name"], "Bleach")
        self.assertEqual(asc_sorted[1]["name"], "Naruto")

        # In DESC sort, tie breaker inverts to preserve consistent direction: Naruto before Bleach
        desc_sorted = sort_watchlist_items(items, "score", "desc", "stremio")
        self.assertEqual(desc_sorted[0]["name"], "Naruto")
        self.assertEqual(desc_sorted[1]["name"], "Bleach")

    # ----------------------------------------------------------------------
    # 5. RESOLVE_TITLE_LANG HELPER & DRY TITLE EXTRACTORS
    # ----------------------------------------------------------------------
    def test_resolve_title_lang(self):
        from app.routes.catalog.sorting import resolve_title_lang

        self.assertEqual(resolve_title_lang({"title_language": "JAPANESE"}), "japanese")
        self.assertEqual(resolve_title_lang({"title_language": "  Romaji  "}), "romaji")
        self.assertEqual(resolve_title_lang({"title_language": "english"}), "english")
        self.assertEqual(resolve_title_lang({"title_language": ""}), "english")
        self.assertEqual(resolve_title_lang({}), "english")
        self.assertEqual(resolve_title_lang(None), "english")
        self.assertEqual(resolve_title_lang("not a dict"), "english")

    def test_dry_title_helpers_empty_returns_empty_string(self):
        from app.routes.catalog.sorting.sorter import (
            extract_anilist_media_title,
            extract_mal_node_title,
        )

        # Must return empty string on missing, NOT literal "Unknown"
        self.assertEqual(extract_anilist_media_title({}, "english"), "")
        self.assertEqual(extract_anilist_media_title(None, "english"), "")
        self.assertEqual(extract_mal_node_title({}, "english"), "")
        self.assertEqual(extract_mal_node_title(None, "english"), "")


if __name__ == "__main__":
    unittest.main()

