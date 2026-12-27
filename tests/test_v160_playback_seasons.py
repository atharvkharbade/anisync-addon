import tests  # noqa: F401  isort: skip

import unittest
from unittest.mock import patch

import mongomock

from app.services.recommendations import playback_history

# Attack on Titan: one IMDb/TMDB series ID, one anime entry per season or part.
AOT = [
    ("16498", "16498", 1), ("18397", "18397", None), ("25777", "20958", 2),
    ("35760", "99147", 3), ("38524", "104578", 3),
]
EPISODES = {"99147": 12, "104578": 10}


def database(episodes=EPISODES):
    db = mongomock.MongoClient().db
    for mal_id, anilist_id, season in AOT:
        doc = {"mal_id": mal_id, "anilist_id": anilist_id, "imdb_id": "tt2560140", "tmdb_tv_id": "1429"}
        if season:
            doc["tvdb_season"] = season
        db.fribb_mappings.insert_one(doc)
    db.fribb_mappings.insert_one({"mal_id": "1", "anilist_id": "1", "imdb_id": "tt0213338", "tmdb_tv_id": "30991"})
    for anilist_id, count in episodes.items():
        db.anime_features.insert_one({"_id": int(anilist_id), "media": {"episodes": count}})
    return db


def nuvio(content_id, season=None, episode=None, kind="series"):
    return {"content_id": content_id, "content_type": kind, "title": "x", "season": season, "episode": episode,
            "watched_at": 1700000000000}


class SharedSeriesIdTests(unittest.TestCase):
    def rows(self, watched, db=None):
        with patch.object(playback_history, "db", db or database()):
            return [(row["mal_id"], row["status"]) for row in playback_history.nuvio_rows(watched, [])]

    def test_episode_picks_the_season_entry(self):
        self.assertEqual(self.rows([nuvio("tt2560140", 2, 5)]), [("25777", "watching")])

    def test_episode_picks_the_part_within_a_split_season(self):
        self.assertEqual(self.rows([nuvio("tt2560140", 3, 12), nuvio("tt2560140", 3, 13)]), [
            ("35760", "watching"), ("38524", "watching"),
        ])

    def test_split_season_without_episode_counts_is_skipped(self):
        self.assertEqual(self.rows([nuvio("tt2560140", 3, 13)], database({})), [])

    def test_episode_past_the_known_parts_is_skipped(self):
        self.assertEqual(self.rows([nuvio("tt2560140", 3, 40), nuvio("tt2560140", 9, 1)]), [])

    def test_tmdb_series_id_uses_the_same_seasons(self):
        self.assertEqual(self.rows([nuvio("tmdb:1429", 1, 3)]), [("16498", "watching")])

    def test_whole_show_marks_every_season_completed(self):
        self.assertEqual(self.rows([nuvio("tt2560140")]), [
            ("16498", "completed"), ("25777", "completed"), ("35760", "completed"), ("38524", "completed"),
        ])

    def test_whole_show_on_a_single_entry_is_completed(self):
        self.assertEqual(self.rows([nuvio("tt0213338"), nuvio("mal:5")]), [("1", "completed"), ("5", "completed")])

    def test_episode_rows_stay_watching(self):
        self.assertEqual(self.rows([nuvio("mal:5", 1, 3)]), [("5", "watching")])

    def test_stremio_video_id_gives_the_season(self):
        with patch.object(playback_history, "db", database()):
            result = playback_history.stremio_rows([
                {"_id": "tt2560140", "type": "series", "state": {"video_id": "tt2560140:3:15", "timeOffset": 5}},
                {"_id": "tt2560140", "type": "series", "state": {"video_id": "tt9:1:1", "timeOffset": 5}},
            ])
        self.assertEqual([(row["mal_id"], row["status"]) for row in result.rows], [("38524", "watching")])


if __name__ == "__main__":
    unittest.main()
