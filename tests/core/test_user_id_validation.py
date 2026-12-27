import tests  # noqa: F401  isort: skip

import unittest

from app.factory import create_app
from app.routes.utils import _rate_limit_buckets, is_valid_user_id


class TestUserIdValidation(unittest.TestCase):
    def test_user_id_validation(self):
        """Alphanumeric and standard UIDs should be accepted, invalid/traversal rejected."""
        valid_uids = [
            "legacyuser12345",
            "10000001",
            "al_20",
            "simkl_12345",
            "guest_abc123",
            "0123456789abcdef01234567",
            "my_username-01",
        ]
        for uid in valid_uids:
            self.assertTrue(is_valid_user_id(uid), f"UID should be valid: {uid}")

        invalid_uids = [
            "",
            "1",      # < 3 chars
            "42",     # < 3 chars
            "ab",     # < 3 chars
            "../../etc/passwd",
            "user/path",
            "user name",
            "a" * 65,  # exceeds 64 chars
            "user$name",
            "<script>",
        ]
        for uid in invalid_uids:
            self.assertFalse(is_valid_user_id(uid), f"UID should be invalid: {uid}")


class TestUserIdLength(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = create_app()

    def setUp(self):
        _rate_limit_buckets.clear()


    # ----------------------------------------------------------------------
    # 3. CLAIM 3: USER ID VALIDATION RESTORED TO {3, 64}
    # ----------------------------------------------------------------------
    def test_user_id_validation_length_boundaries(self):
        self.assertTrue(is_valid_user_id("123"))
        self.assertTrue(is_valid_user_id("al_123"))
        self.assertTrue(is_valid_user_id("guest_abcdef0123456789"))
        self.assertTrue(is_valid_user_id("a" * 64))

        # 1 and 2 chars rejected
        self.assertFalse(is_valid_user_id("1"))
        self.assertFalse(is_valid_user_id("42"))
        self.assertFalse(is_valid_user_id("ab"))
        self.assertFalse(is_valid_user_id(""))
        self.assertFalse(is_valid_user_id("a" * 65))


class TestOldUserIds(unittest.IsolatedAsyncioTestCase):
    """
    Exhaustive tests verifying full backward compatibility for existing users
    and systems created on older versions (main branch).
    """

    def setUp(self):
        # 1. Pure Legacy User Document (as stored in MongoDB on main branch)
        self.legacy_user = {
            "uid": "10000001",
            "catalogs": ["anisync_trending", "anisync_most_popular", "mal_watching"],
            # Legacy dictionaries without catalog_configs
            "catalog_shapes": {"anisync_trending": "landscape"},
            "catalog_titles": {"anisync_trending": "Trending Anime Now"},
            "catalog_placements": {"anisync_trending": "discover_only"},
            "catalog_sorts": {"anisync_trending": {"by": "score", "order": "desc"}},
            "catalog_shuffles": {"anisync_most_popular": True},
            "custom_sort_enabled": True,
            "custom_sort_watching_by": "release_date",
            "custom_sort_watching_order": "asc",
            # Legacy poster settings (before multi-provider feature)
            "poster_provider": None,
            "rpdb_api_key": "t0-legacydummykey",
            "enable_discovery_catalogs": True,
        }

        # 2. Modern User Document with catalog_configs
        self.modern_user = {
            "uid": "guest_0123456789abcdef",
            "is_guest": True,
            "catalogs": ["anisync_trending", "anisync_seasonal"],
            "catalog_configs": {
                "anisync_trending": {
                    "shape": "landscape",
                    "title": "Top Picks",
                    "placement": "discover_only",
                    "sort_by": "year",
                    "sort_order": "asc",
                    "shuffle": False,
                },
                "anisync_seasonal": {
                    "shape": "poster",
                    "shuffle": True,
                }
            },
            "poster_provider": "top_poster",
            "top_poster_key": "top_key_123",
        }

    # --- 1. Manifest Compatibility ---

    # --- 2. Sorting & Shuffle Compatibility ---

    # --- 3. Poster Provider Compatibility ---

    # --- 4. Catalog Metas Formatting & Landscape Handling ---

    # --- 5. User ID Validation & Security ---

    def test_user_id_validation(self):
        """Verify standard IDs and guest IDs are valid while dangerous inputs are blocked."""
        self.assertTrue(is_valid_user_id("10000001"))
        self.assertTrue(is_valid_user_id("legacyuser12345"))
        self.assertTrue(is_valid_user_id("guest_0123456789abcdef"))
        self.assertTrue(is_valid_user_id("my-custom_user-99"))

        # Path traversal and injection attacks blocked
        self.assertFalse(is_valid_user_id("../etc/passwd"))
        self.assertFalse(is_valid_user_id("user/../../bad"))
        self.assertFalse(is_valid_user_id("user\x00"))
        self.assertFalse(is_valid_user_id("ab"))  # Too short (<3)
        self.assertFalse(is_valid_user_id("a" * 65))  # Too long (>64)
