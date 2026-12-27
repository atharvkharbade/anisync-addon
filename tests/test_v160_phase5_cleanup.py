import tests  # noqa: F401  isort: skip

import unittest
from unittest.mock import AsyncMock, patch

from app.services.recommendations import cache, slots


class CleanupTest(unittest.IsolatedAsyncioTestCase):
    async def test_summary_contains_counts_without_full_uid(self):
        uid = "very_private_user_id"
        with (
            patch.object(cache, "get_user", return_value={"uid": uid, "enable_recommendations": True}),
            patch.object(cache, "claim_write_lease", return_value="owner"),
            patch.object(cache, "release_write_lease"),
            patch(
                "app.services.recommendations.engine._update_recommendations_cache_impl",
                AsyncMock(return_value={"anisync_rec": 2}),
            ),
            self.assertLogs("anisync.recs", "INFO") as log,
        ):
            await cache.update_recommendations_cache(uid)
        self.assertEqual(len(log.output), 1)
        self.assertNotIn(uid, log.output[0])
        self.assertIn("AniList_attempts=0", log.output[0])
        self.assertIn("'anisync_rec': 2", log.output[0])

    def test_cleanup_retains_legacy_liked_until_assignment(self):
        with (
            patch.object(slots, "recommendations_cache_collection") as collection,
            patch.object(slots, "publish_recommendations", return_value=True) as publish,
        ):
            collection.find_one.side_effect = [
                {"liked_items": [{"description": "Old reason  \n\nSynopsis"}]},
                {"liked_items": [], "slots_ever_assigned": True},
            ]
            self.assertTrue(slots.publish_slot_snapshot("uid", "owner", {}, {}, [], []))
            first = publish.call_args
            self.assertNotIn("liked_items", first.kwargs["remove_fields"])
            self.assertEqual(first.args[2]["liked_items"], [{"description": "Synopsis"}])
            self.assertTrue(slots.publish_slot_snapshot("uid", "owner", {}, {}, [], []))
            second = publish.call_args
            self.assertIn("liked_items", second.kwargs["remove_fields"])
            self.assertIn("genre_1_items", second.kwargs["remove_fields"])
