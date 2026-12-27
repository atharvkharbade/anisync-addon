"""
Unit tests for Kitsu title fallback cache poisoning protection.
Tests metadata gates, non-circular forward validation, insert-only fallback caching,
negative caching, and Simkl delegation safety.
"""

import tests  # noqa: F401  isort: skip

import unittest
from datetime import UTC, datetime
from unittest.mock import AsyncMock, patch

from app.lib.id_resolver.remote import (
    check_episode_gate,
    check_format_gate,
    check_title_gate,
    check_year_gate,
    search_kitsu_by_title,
)
from app.lib.id_resolver.resolvers import (
    _verified_title_fallback,
)
from app.services.db import (
    cache_fallback_ids,
    cache_ids,
    id_cache_collection,
    id_fallback_misses_collection,
    is_fallback_miss,
    record_fallback_miss,
)


class TestKitsuGates(unittest.TestCase):
    """Test individual deterministic gates in remote.py."""

    def test_title_gate_exact_and_article_stripping(self):
        # Exact match after article stripping
        passed, is_exact, reason = check_title_gate(
            ["The Apothecary Diaries"], ["Apothecary Diaries"]
        )
        self.assertTrue(passed)
        self.assertTrue(is_exact)

        passed, is_exact, _ = check_title_gate(
            ["Sousou no Frieren"], ["Sousou no Frieren"]
        )
        self.assertTrue(passed)
        self.assertTrue(is_exact)

    def test_title_gate_sequel_marker_mismatch(self):
        # Mob Psycho 100 vs II (Roman numeral marker mismatch)
        passed, _, reason = check_title_gate(["Mob Psycho 100"], ["Mob Psycho 100 II"])
        self.assertFalse(passed)
        self.assertIn("Marker mismatch", reason)

        # Bocchi the Rock! Movie vs TV
        passed, _, reason = check_title_gate(
            ["Bocchi the Rock! Movie"], ["Bocchi the Rock!"]
        )
        self.assertFalse(passed)
        self.assertIn("Marker mismatch", reason)

        # Attack on Titan Season 2 vs Season 3
        passed, _, reason = check_title_gate(
            ["Attack on Titan Season 2"], ["Attack on Titan Season 3"]
        )
        self.assertFalse(passed)
        self.assertIn("Marker mismatch", reason)

    def test_title_gate_first_token_mismatch(self):
        # Maomao vs Kusuriya
        passed, _, reason = check_title_gate(
            ["Maomao no Hitorigoto 3rd Season"], ["Kusuriya no Hitorigoto 3rd Season"]
        )
        self.assertFalse(passed)
        self.assertIn("First token mismatch", reason)

    def test_title_gate_synonym_numbers_match(self):
        # Season 2 vs 2nd Season
        passed, is_exact, _ = check_title_gate(
            ["Attack on Titan Season 2"], ["Attack on Titan 2nd Season"]
        )
        self.assertTrue(passed)
        self.assertFalse(is_exact)

    def test_format_gate(self):
        # Identical formats
        self.assertTrue(check_format_gate("TV", "TV"))
        self.assertTrue(check_format_gate("tv", "TV"))
        self.assertTrue(check_format_gate("movie", "MOVIE"))

        # Allowed cross-match
        self.assertTrue(check_format_gate("TV", "TV_SHORT"))
        self.assertTrue(check_format_gate("TV_SHORT", "TV"))

        # Conflicting formats
        self.assertFalse(check_format_gate("ONA", "TV"))
        self.assertFalse(check_format_gate("MOVIE", "TV"))
        self.assertFalse(check_format_gate("SPECIAL", "TV"))
        self.assertFalse(check_format_gate("OVA", "TV"))

    def test_year_gate(self):
        # Within +/- 1 year
        self.assertTrue(check_year_gate(2024, 2024))
        self.assertTrue(check_year_gate(2024, 2025))
        self.assertTrue(check_year_gate(2025, 2024))

        # Diverged years (e.g. Gintama 2006 vs Gintama' 2011)
        self.assertFalse(check_year_gate(2006, 2011))
        self.assertFalse(check_year_gate(2023, 2026))

    def test_episode_gate(self):
        # <= 12 episodes must be exact
        self.assertTrue(check_episode_gate(12, 12))
        self.assertFalse(check_episode_gate(11, 12))

        # > 12 episodes can be within +/- 1
        self.assertTrue(check_episode_gate(24, 24))
        self.assertTrue(check_episode_gate(24, 25))
        self.assertFalse(check_episode_gate(24, 12))


class TestSearchKitsuByTitle(unittest.IsolatedAsyncioTestCase):
    """Test full search_kitsu_by_title candidate evaluation."""

    @patch("app.lib.id_resolver.remote.get_client")
    async def test_search_rejects_format_and_title_mismatches(self, mock_client_factory):
        mock_client = AsyncMock()
        mock_client_factory.return_value = mock_client

        # Mock Kitsu returning Kusuriya S3 (TV, 2026, 12 eps) when searching for Maomao S3 (ONA, 2024, 24 eps)
        mock_client.get.return_value = AsyncMock(
            status_code=200,
            json=lambda: {
                "data": [
                    {
                        "id": "50021",
                        "attributes": {
                            "canonicalTitle": "Kusuriya no Hitorigoto 3rd Season",
                            "titles": {"en_jp": "Kusuriya no Hitorigoto 3rd Season"},
                            "subtype": "tv",
                            "startDate": "2026-01-10",
                            "episodeCount": 12,
                        },
                    }
                ]
            },
        )

        query_info = {
            "titles": ["Maomao no Hitorigoto 3rd Season"],
            "format": "ONA",
            "year": 2024,
            "episodes": 24,
        }

        res = await search_kitsu_by_title(query_info)
        self.assertIsNone(res, "Kusuriya S3 should be rejected when searching for Maomao S3")

    @patch("app.lib.id_resolver.remote.get_client")
    async def test_search_ambiguity_returns_none(self, mock_client_factory):
        mock_client = AsyncMock()
        mock_client_factory.return_value = mock_client

        # Mock two candidates passing non-exact
        mock_client.get.return_value = AsyncMock(
            status_code=200,
            json=lambda: {
                "data": [
                    {
                        "id": "1001",
                        "attributes": {
                            "canonicalTitle": "Hero Academy Season 1",
                            "titles": {},
                            "subtype": "tv",
                            "startDate": "2020-04-01",
                            "episodeCount": 12,
                        },
                    },
                    {
                        "id": "1002",
                        "attributes": {
                            "canonicalTitle": "Hero Academy 1st Season",
                            "titles": {},
                            "subtype": "tv",
                            "startDate": "2020-04-01",
                            "episodeCount": 12,
                        },
                    },
                ]
            },
        )

        query_info = {
            "titles": ["Hero Academy S1"],
            "format": "TV",
            "year": 2020,
            "episodes": 12,
        }

        res = await search_kitsu_by_title(query_info)
        self.assertIsNone(res, "Ambiguous multiple candidates without exact match must return None")


class TestForwardValidationAndCacheProtection(unittest.IsolatedAsyncioTestCase):
    """Test forward validation, insert-only caching, and negative caching."""

    def setUp(self):
        # Use dedicated test kitsu ID
        self.test_kid = 9999901
        self.test_mal = "888801"
        self.test_spin_mal = "888802"
        id_cache_collection.delete_many({"kitsu_id": self.test_kid})
        id_fallback_misses_collection.delete_many({"source_id": {"$in": [self.test_mal, self.test_spin_mal]}})

    def tearDown(self):
        id_cache_collection.delete_many({"kitsu_id": self.test_kid})
        id_fallback_misses_collection.delete_many({"source_id": {"$in": [self.test_mal, self.test_spin_mal]}})

    def test_cache_fallback_ids_insert_only(self):
        # 1. Existing verified doc
        now = datetime.now(UTC).replace(tzinfo=None)
        id_cache_collection.insert_one({
            "kitsu_id": self.test_kid,
            "mal_id": self.test_mal,
            "anilist_id": "77701",
            "created_at": now,
            "updated_at": now,
        })

        # 2. Speculative fallback attempts to write conflicting IDs
        cache_fallback_ids(str(self.test_kid), mal_id=self.test_spin_mal, anilist_id="77702")

        doc = id_cache_collection.find_one({"kitsu_id": self.test_kid})
        self.assertEqual(doc["mal_id"], self.test_mal, "Existing doc must not be overwritten by fallback")
        self.assertEqual(doc["anilist_id"], "77701")
        self.assertNotIn("is_fallback", doc)

        # 3. Clean insert on non-existent doc
        id_cache_collection.delete_one({"kitsu_id": self.test_kid})
        cache_fallback_ids(str(self.test_kid), mal_id=self.test_spin_mal, anilist_id="77702")
        new_doc = id_cache_collection.find_one({"kitsu_id": self.test_kid})
        self.assertEqual(new_doc["mal_id"], self.test_spin_mal)
        self.assertTrue(new_doc.get("is_fallback"))

        # 4. Authoritative write clears is_fallback flag
        cache_ids(str(self.test_kid), mal_id=self.test_mal, anilist_id="77701")
        upgraded_doc = id_cache_collection.find_one({"kitsu_id": self.test_kid})
        self.assertEqual(upgraded_doc["mal_id"], self.test_mal)
        self.assertNotIn("is_fallback", upgraded_doc)

    def test_negative_caching(self):
        source = "mal"
        sid = "9999999"
        self.assertFalse(is_fallback_miss(source, sid))

        record_fallback_miss(source, sid, "Not found on Kitsu")
        self.assertTrue(is_fallback_miss(source, sid))

        # Cleanup
        id_fallback_misses_collection.delete_many({"source": source, "source_id": sid})

    @patch("app.lib.id_resolver.resolvers.get_client")
    @patch("app.lib.id_resolver.resolvers._try_arm")
    @patch("app.lib.id_resolver.resolvers.search_kitsu_by_title")
    async def test_forward_validation_rejects_prepoisoned_conflict(
        self, mock_search, mock_arm, mock_client
    ):
        # Simulate candidate kitsu_id 50021 returned by title search
        mock_search.return_value = str(self.test_kid)

        # Authoritative ARM says candidate belongs to main show (mal=888801)
        mock_arm.return_value = (self.test_mal, "77701")

        # Query is for spin-off (mal=888802)
        query_info = {
            "titles": ["Spin-off Title"],
            "format": "ONA",
            "year": 2024,
            "episodes": 12,
        }

        # Pre-poison cache with the spin-off ID to verify resolve() is NOT called circularly
        id_cache_collection.insert_one({
            "kitsu_id": self.test_kid,
            "mal_id": self.test_spin_mal,
            "anilist_id": "77702",
        })

        res = await _verified_title_fallback(
            query_info,
            mal_id=self.test_spin_mal,
            anilist_id="77702",
            source="mal",
            source_id=self.test_spin_mal,
        )

        self.assertIsNone(res, "Forward validation must reject candidate that authoritatively belongs to another anime")
        self.assertTrue(is_fallback_miss("mal", self.test_spin_mal), "Rejected ID must be written to negative cache")


class TestReviewRegressions(unittest.IsolatedAsyncioTestCase):
    """Regressions found in review."""

    def setUp(self):
        self.test_kid = 9999902
        self.test_mal = "888803"
        id_cache_collection.delete_many({"kitsu_id": self.test_kid})
        id_fallback_misses_collection.delete_many({"source_id": self.test_mal})

    def tearDown(self):
        id_cache_collection.delete_many({"kitsu_id": self.test_kid})
        id_fallback_misses_collection.delete_many({"source_id": self.test_mal})

    def test_single_letter_x_is_not_a_roman_numeral(self):
        passed, _, _ = check_title_gate(["Spy x Family Season 2"], ["SPY\u00d7FAMILY Season 2"])
        self.assertTrue(passed)
        passed, _, _ = check_title_gate(["Hunter x Hunter"], ["HUNTER\u00d7HUNTER"])
        self.assertTrue(passed)
        passed, _, _ = check_title_gate(["Overlord"], ["Overlord II"])
        self.assertFalse(passed)

    def test_cjk_season_digits_are_markers(self):
        # Maomao S3 query matched the S2 entry through its Japanese title
        passed, _, _ = check_title_gate(["猫猫のひとりごと 第3期"], ["猫猫のひとりごと 第2期"])
        self.assertFalse(passed)
        passed, _, _ = check_title_gate(["猫猫のひとりごと 第3期"], ["猫猫のひとりごと 第3期"])
        self.assertTrue(passed)

    @patch("app.lib.id_resolver.resolvers.get_client")
    @patch("app.lib.id_resolver.resolvers._try_arm")
    @patch("app.lib.id_resolver.resolvers.search_kitsu_by_title")
    async def test_unverifiable_authoritative_mapping_is_rejected(self, mock_search, mock_arm, _client):
        # Query knows only a MAL id; ARM maps the candidate only to an AniList id -> nothing to compare
        mock_search.return_value = str(self.test_kid)
        mock_arm.return_value = (None, "77709")
        res = await _verified_title_fallback(
            {"titles": ["X"]}, mal_id=self.test_mal, source="mal", source_id=self.test_mal
        )
        self.assertIsNone(res)
        self.assertIsNone(id_cache_collection.find_one({"kitsu_id": self.test_kid}))

    @patch("app.lib.id_resolver.resolvers.get_client")
    @patch("app.lib.id_resolver.resolvers._try_fribb", new_callable=AsyncMock, return_value=(None, None))
    @patch("app.lib.id_resolver.resolvers._try_anizp", new_callable=AsyncMock, return_value=(None, None))
    @patch("app.lib.id_resolver.resolvers._try_arm", new_callable=AsyncMock, side_effect=TimeoutError())
    @patch("app.lib.id_resolver.resolvers.search_kitsu_by_title")
    async def test_failed_forward_check_does_not_cache_guess(self, mock_search, *_mocks):
        mock_search.return_value = str(self.test_kid)
        res = await _verified_title_fallback(
            {"titles": ["X"]}, mal_id=self.test_mal, source="mal", source_id=self.test_mal
        )
        self.assertIsNone(res)
        self.assertIsNone(id_cache_collection.find_one({"kitsu_id": self.test_kid}))

    @patch("app.lib.id_resolver.resolvers.get_client")
    async def test_negative_cache_does_not_hide_authoritative_arm(self, mock_client_factory):
        from unittest.mock import MagicMock

        from app.lib.id_resolver.resolvers import resolve_mal_to_kitsu

        record_fallback_miss("mal", self.test_mal, "earlier failure")
        arm_resp = MagicMock(status_code=200)
        arm_resp.json.return_value = {"kitsu": self.test_kid, "anilist": 77710}
        client = AsyncMock()
        client.get.return_value = arm_resp
        mock_client_factory.return_value = client

        res = await resolve_mal_to_kitsu(self.test_mal)
        self.assertEqual(res, str(self.test_kid))

    def test_attach_simkl_id_never_upserts_or_replaces(self):
        from app.services.db import attach_simkl_id

        attach_simkl_id(str(self.test_kid), "5551")
        self.assertIsNone(id_cache_collection.find_one({"kitsu_id": self.test_kid}))

        id_cache_collection.insert_one({"kitsu_id": self.test_kid, "mal_id": self.test_mal, "simkl_id": "5551"})
        attach_simkl_id(str(self.test_kid), "5552")
        self.assertEqual(id_cache_collection.find_one({"kitsu_id": self.test_kid})["simkl_id"], "5551")


if __name__ == "__main__":
    unittest.main()
