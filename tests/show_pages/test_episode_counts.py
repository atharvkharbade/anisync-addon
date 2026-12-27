import tests  # noqa: F401  isort: skip

import datetime as dt
import types
import unittest
from datetime import UTC, datetime
from unittest.mock import MagicMock, patch

from app.routes.meta.stremio import _anilist_air_times, _tvdb_episode_by_air_date, map_kitsu_to_stremio
from app.services import playback_events
from app.services.show_details import _airing_times
from app.services.tvdb import _trim_episodes


class AiringEpisodeFallbackTests(unittest.TestCase):
    def test_trim_keeps_absolute_screencap_and_air_date(self):
        [ep] = _trim_episodes([{
            "id": 1, "seasonNumber": 1, "number": 14, "name": "Runaway Senpai and You",
            "image": "/banners/v4/episode/1/screencap/a.jpg", "aired": "2026-10-13",
        }])
        self.assertEqual(ep["image"], "https://artworks.thetvdb.com/banners/v4/episode/1/screencap/a.jpg")
        self.assertEqual(ep["aired"], "2026-10-13")

    def test_trim_drops_missing_or_odd_images(self):
        [a, b] = _trim_episodes([
            {"id": 1, "seasonNumber": 1, "number": 1},
            {"id": 2, "seasonNumber": 1, "number": 2, "image": "ftp://x/y.jpg"},
        ])
        self.assertEqual((a["image"], a["aired"], b["image"]), ("", "", ""))

    def test_airing_schedule_parsing(self):
        parsed = _airing_times({"nodes": [
            {"episode": 1, "airingAt": 1797343200}, {"episode": None, "airingAt": 5}, {"episode": 2},
        ]})
        self.assertEqual(parsed, {"1": 1797343200})
        self.assertEqual(_airing_times(None), {})
        times = _anilist_air_times({"aired": parsed})
        self.assertEqual(times[1], datetime.fromtimestamp(1797343200, UTC))

    def test_air_date_match_allows_one_day_and_needs_a_unique_hit(self):
        by_se = {
            (1, 13): {"name": "Special", "aired": "2026-03-31"},
            (1, 14): {"name": "Runaway Senpai and You", "aired": "2026-10-13"},
            (1, 15): {"name": "A Distant Indigo Night", "aired": "2026-10-20"},
        }
        # AniList time in UTC can sit on the day before Japan's air date.
        hit = _tvdb_episode_by_air_date(by_se, datetime(2026, 10, 12, 15, 0, tzinfo=UTC))
        self.assertEqual(hit["name"], "Runaway Senpai and You")
        self.assertIsNone(_tvdb_episode_by_air_date(by_se, datetime(2026, 11, 30, tzinfo=UTC)))
        self.assertIsNone(_tvdb_episode_by_air_date(by_se, None))

    def test_double_episode_day_is_ambiguous(self):
        by_se = {(1, 1): {"aired": "2026-10-04"}, (1, 2): {"aired": "2026-10-04"}}
        self.assertIsNone(_tvdb_episode_by_air_date(by_se, datetime(2026, 10, 4, tzinfo=UTC)))


class TestFinishedSpecialEpisodeCap(unittest.TestCase):
    def test_ocean_waves_finished_count_caps_split_anizip_episodes(self):
        kitsu = {
            "data": {
                "id": "666",
                "type": "anime",
                "attributes": {
                    "canonicalTitle": "Umi ga Kikoeru",
                    "titles": {"en": "Ocean Waves"},
                    "subtype": "special",
                    "status": "finished",
                    "episodeCount": 1,
                },
            }
        }
        anizp = {
            "episodeCount": 1,
            "episodes": {str(i): {"episodeNumber": i, "title": {"en": f"Part {i}"}} for i in range(1, 7)},
        }
        meta = map_kitsu_to_stremio(kitsu, "kitsu:666", anizp_data=anizp, canonical_total_episodes=None)
        self.assertEqual(len(meta["videos"]), 1)

    def test_airing_show_with_extra_anizip_episodes_is_not_capped(self):
        kitsu = {
            "data": {
                "id": "100",
                "type": "anime",
                "attributes": {
                    "canonicalTitle": "Airing Show",
                    "subtype": "tv",
                    "status": "current",
                    "episodeCount": 1,
                },
            }
        }
        anizp = {
            "episodeCount": 1,
            "episodes": {str(i): {"episodeNumber": i} for i in range(1, 5)},
        }
        meta = map_kitsu_to_stremio(kitsu, "kitsu:100", anizp_data=anizp)
        self.assertEqual(len(meta["videos"]), 4)

    def test_finished_show_with_disagreeing_counts_is_not_capped(self):
        kitsu = {
            "data": {
                "id": "101",
                "type": "anime",
                "attributes": {
                    "canonicalTitle": "Disagreeing Show",
                    "subtype": "tv",
                    "status": "finished",
                    "episodeCount": 12,
                },
            }
        }
        anizp = {
            "episodeCount": 13,
            "episodes": {str(i): {"episodeNumber": i} for i in range(1, 14)},
        }
        meta = map_kitsu_to_stremio(kitsu, "kitsu:101", anizp_data=anizp)
        self.assertEqual(len(meta["videos"]), 13)


class TestAiringEpisodeCap(unittest.IsolatedAsyncioTestCase):

    def test_animeschedule_hiatus_and_delayed_episodes(self):
        ids = types.SimpleNamespace(kitsu_id="1", mal_id="62484", anilist_id=None, simkl_id=None)
        now = dt.datetime.now(dt.UTC).replace(tzinfo=None)
        week = dt.timedelta(days=7)

        def fake_db(schedule):
            collections = {
                "anilist_airing_cache": MagicMock(find_one=MagicMock(return_value=None)),
                "animeschedule_episodes": MagicMock(find=MagicMock(return_value=schedule)),
            }
            return MagicMock(get_collection=lambda name: collections[name])

        # Only upcoming ep 13 in DB -> cap 12
        with patch("app.services.db.db", fake_db([{"episode": 13, "at": now + week, "kind": "time"}])):
            self.assertEqual(playback_events._aired_episode_cap(ids), 12)

        # Aired 1-5, delayed 6 (at in past, until in future or missing), upcoming 7 -> cap 5
        for until in (now + dt.timedelta(days=2), None):
            rows = [
                *({"episode": ep, "at": now - week, "kind": "time"} for ep in range(1, 6)),
                {"episode": 6, "at": now - dt.timedelta(hours=3), "kind": "delayed", "until": until},
                {"episode": 7, "at": now + week, "kind": "time"},
            ]
            with patch("app.services.db.db", fake_db(rows)):
                self.assertEqual(playback_events._aired_episode_cap(ids), 5)

        # Same, but ep 6's until has passed and no time row -> cap 6 (min_upcoming 7)
        expired_delay = [
            *({"episode": ep, "at": now - week, "kind": "time"} for ep in range(1, 6)),
            {"episode": 6, "at": now - week, "kind": "delayed", "until": now - dt.timedelta(hours=1)},
            {"episode": 7, "at": now + week, "kind": "time"},
        ]
        with patch("app.services.db.db", fake_db(expired_delay)):
            self.assertEqual(playback_events._aired_episode_cap(ids), 6)

        # Normal aired 1-9 and upcoming 10 -> 9
        normal = [
            *({"episode": ep, "at": now - week, "kind": "time"} for ep in range(1, 10)),
            {"episode": 10, "at": now + week, "kind": "time"},
        ]
        with patch("app.services.db.db", fake_db(normal)):
            self.assertEqual(playback_events._aired_episode_cap(ids), 9)

    def test_anilist_stale_airing_at_uses_episode_cap(self):
        ids = types.SimpleNamespace(kitsu_id="1", mal_id=None, anilist_id="198727", simkl_id=None)
        now_epoch = int(dt.datetime.now(dt.UTC).timestamp())

        def fake_db(next_ep):
            collections = {
                "anilist_airing_cache": MagicMock(find_one=MagicMock(return_value={"status": "RELEASING", "nextAiringEpisode": next_ep})),
                "animeschedule_episodes": MagicMock(find=MagicMock(return_value=[])),
            }
            return MagicMock(get_collection=lambda name: collections[name])

        with patch("app.services.db.db", fake_db({"episode": 11, "airingAt": now_epoch - 60})):
            self.assertEqual(playback_events._aired_episode_cap(ids), 11)
        with patch("app.services.db.db", fake_db({"episode": 11, "airingAt": now_epoch + 3600})):
            self.assertEqual(playback_events._aired_episode_cap(ids), 10)
        with patch("app.services.db.db", fake_db({"episode": 11})):
            self.assertEqual(playback_events._aired_episode_cap(ids), 10)


class TestAiredCapSources(unittest.IsolatedAsyncioTestCase):

    def test_aired_episode_cap_reads_anilist_then_animeschedule(self):
        ids = types.SimpleNamespace(kitsu_id="1", mal_id="62484", anilist_id="198727", simkl_id=None)
        now = dt.datetime.now(dt.UTC).replace(tzinfo=None)

        def fake_db(airing, schedule):
            collections = {
                "anilist_airing_cache": MagicMock(find_one=MagicMock(return_value=airing)),
                "animeschedule_episodes": MagicMock(find=MagicMock(return_value=schedule)),
            }
            return MagicMock(get_collection=lambda name: collections[name])

        with patch("app.services.db.db", fake_db({"status": "RELEASING", "nextAiringEpisode": {"episode": 11}}, [])):
            self.assertEqual(playback_events._aired_episode_cap(ids), 10)
        with patch("app.services.db.db", fake_db({"status": "NOT_YET_RELEASED", "nextAiringEpisode": None}, [])):
            self.assertEqual(playback_events._aired_episode_cap(ids), 0)
        week = dt.timedelta(days=7)
        schedule = [{"episode": 9, "at": now - week}, {"episode": 10, "at": now - dt.timedelta(hours=1)}, {"episode": 11, "at": now + week}]
        with patch("app.services.db.db", fake_db(None, schedule)):
            self.assertEqual(playback_events._aired_episode_cap(ids), 10)
        finished = [{"episode": 12, "at": now - week}]
        with patch("app.services.db.db", fake_db({"status": "FINISHED", "nextAiringEpisode": None}, finished)):
            self.assertIsNone(playback_events._aired_episode_cap(ids))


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
