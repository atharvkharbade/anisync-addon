import tests  # noqa: F401  isort: skip

import unittest
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

from app.api.kitsu import LibraryResult
from app.services.recommendations import history


class HistoryTest(unittest.IsolatedAsyncioTestCase):
    async def test_cross_tracker_merge_and_partial_library(self):
        database = MagicMock()
        database.fribb_mappings.find.return_value = [{"kitsu_id": 30, "mal_id": "10", "anilist_id": "20"}]
        database.get_collection.return_value.find.return_value = []
        mal = {
            "data": [
                {
                    "node": {"id": 10, "title": "Anime", "num_episodes": 12},
                    "list_status": {
                        "status": "completed",
                        "updated_at": "2025-01-02T00:00:00Z",
                        "finish_date": "2025-01-01",
                        "num_episodes_watched": 12,
                        "num_times_rewatched": 1,
                    },
                }
            ]
        }
        anilist = {
            "lists": [
                {
                    "entries": [
                        {
                            "media": {"id": 20, "idMal": 10},
                            "status": "COMPLETED",
                            "score": 3,
                            "recommendationScore": 3,
                            "completedAt": {"year": 2025, "month": None},
                        }
                    ]
                }
            ]
        }
        kitsu = LibraryResult(
            [
                {
                    "kitsu_id": "30",
                    "status": "planned",
                    "ratingTwenty": 10,
                    "progressedAt": "2025-02-02T00:00:00Z",
                    "reconsumeCount": 2,
                    "anime": {"episodeCount": 12},
                }
            ],
            complete=False,
        )
        user = {
            "mal_access_token": "mal",
            "anilist_token": "al",
            "anilist_id": "1",
            "kitsu_link_id": "link",
            "kitsu_user_id": "1",
        }
        with (
            patch.object(history, "db", database),
            patch.object(history.mal_api, "get_user_anime_list", AsyncMock(return_value=mal)),
            patch.object(history.anilist_api, "get_user_anime_list", AsyncMock(return_value=anilist)),
            patch.object(history, "get_kitsu_grant", return_value={"link_id": "link"}),
            patch.object(history, "call_with_kitsu_token", AsyncMock(return_value=kitsu)),
        ):
            shows, watched_mal, watched_anilist, watched_kitsu, titles = await history.fetch_user_watchlist_history(
                user, "uid"
            )
        self.assertFalse(shows.complete)
        self.assertEqual((watched_mal, watched_anilist, watched_kitsu), ({"10"}, {"20"}, {"30"}))
        self.assertEqual(len(shows), 1)
        self.assertIn("anime", titles)
        self.assertEqual(shows["10"]["completed_at"], datetime(2025, 1, 1, tzinfo=UTC))
        self.assertEqual(shows["10"]["updated_at"], datetime(2025, 2, 2, tzinfo=UTC))
        self.assertEqual((shows["10"]["rating"], shows["10"]["progress"], shows["10"]["repeat"]), (5, 12, 2))

    def test_simkl_unknown_date_and_rewatch_are_unknown(self):
        show = history._simkl_show(
            {
                "anime": {"title": "A", "ids": {"simkl": 1}},
                "watched_episodes_count": 0,
                "total_episodes_count": 12,
                "list": "dropped",
            }
        )
        self.assertEqual(show["progress"], 0)
        self.assertEqual(show["episodes"], 12)
        for field in ("updated_at", "completed_at", "repeat"):
            self.assertIsNone(show[field])
