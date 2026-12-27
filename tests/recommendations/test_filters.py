import tests  # noqa: F401  isort: skip

import unittest
from unittest.mock import Mock, patch

from app.services.recommendations import filters as rec_filters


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


class TestSpecialsLeftOut(unittest.IsolatedAsyncioTestCase):

    def test_rec_filters_exclude_tv_special_cm_pv_and_music(self):
        user = {"hide_nsfw": True}
        for fmt in ("TV_SPECIAL", "CM", "PV", "MUSIC"):
            item = {"name": "Test Anime", "format": fmt, "year": 2022, "anilist_id": "1"}
            self.assertFalse(rec_filters.matches_filters(item, user), fmt)


_nuvio_snapshot_patches = []


def setUpModule():
    # Nuvio sync tests run without the saved watched-history copy (it lives in the database).
    from unittest.mock import patch as _patch

    for target, new in (
        ("app.services.nuvio_watched_push._load_snapshot", lambda *_a, **_k: None),
        ("app.services.nuvio_watched_push._save_snapshot", lambda *_a, **_k: None),
    ):
        patcher = _patch(target, new)
        patcher.start()
        _nuvio_snapshot_patches.append(patcher)


def tearDownModule():
    while _nuvio_snapshot_patches:
        _nuvio_snapshot_patches.pop().stop()
