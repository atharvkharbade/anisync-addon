import tests  # noqa: F401  isort: skip

import unittest
from copy import deepcopy
from datetime import UTC, datetime
from unittest.mock import AsyncMock, Mock, patch

from app.api import anilist as anilist_api
from app.api import mal as mal_api
from app.factory import create_app
from app.services import tracker_compare


class _InMemoryCol:
    def __init__(self, docs=None):
        self.docs = list(docs or [])

    @staticmethod
    def _matches(doc: dict, query: dict) -> bool:
        for k, v in query.items():
            if k == "$or":
                if not any(_InMemoryCol._matches(doc, sub) for sub in v):
                    return False
            elif isinstance(v, dict) and "$in" in v:
                if doc.get(k) not in v["$in"]:
                    return False
            elif doc.get(k) != v:
                return False
        return True

    def find_one(self, query: dict, projection=None):
        return next((deepcopy(d) for d in self.docs if self._matches(d, query)), None)

    def find(self, query: dict):
        return [deepcopy(d) for d in self.docs if self._matches(d, query)]

    def update_one(self, query: dict, update: dict, upsert: bool = False):
        idx = next((i for i, d in enumerate(self.docs) if self._matches(d, query)), None)
        payload = deepcopy(update.get("$set") or {})
        if idx is not None:
            self.docs[idx].update(payload)
        elif upsert:
            doc = dict(query)
            doc.update(payload)
            self.docs.append(doc)


class _InMemoryDB:
    def __init__(self):
        self.users = _InMemoryCol()
        self.id_cache = _InMemoryCol()
        self.fribb_mappings = _InMemoryCol()
        self.tracker_compare_cache = _InMemoryCol()

    def get_collection(self, name: str):
        return getattr(self, name)


class CompareUiAndLanguagesTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.app = create_app()
        self.db = _InMemoryDB()
        db_ref = self.db

        async def _mal_token(uid, force=False):
            doc = db_ref.users.find_one({"uid": uid}) or {}
            return doc.get("mal_access_token")

        mal_patch = patch("app.services.db.get_or_refresh_mal_token", _mal_token)
        mal_patch.start()
        self.addCleanup(mal_patch.stop)

    def _seed_user(self, **overrides) -> dict:
        user = {
            "uid": "user_cmp",
            "name": "MalUser",
            "mal_id": "101",
            "mal_access_token": "mal-tok",
            "anilist_id": "202",
            "anilist_token": "al-tok",
            "title_language": "romaji",
            "last_profile_sync": datetime.now(UTC).replace(tzinfo=None),
        }
        user.update(overrides)
        self.db.users.docs = [dict(user)]
        return user

    async def test_languages_search_refresh_diff_flags_and_route(self):
        user = self._seed_user()
        mal_rows = {
            "data": [
                {
                    "node": {
                        "id": 16498,
                        "title": "Shingeki no Kyojin",
                        "alternative_titles": {"en": "Attack on Titan", "ja": "進撃の巨人"},
                        "num_episodes": 25,
                        "media_type": "tv",
                    },
                    "list_status": {"status": "completed", "num_episodes_watched": 25, "score": 9, "is_rewatching": False},
                },
                {
                    "node": {
                        "id": 30276,
                        "title": "One Punch Man",
                        "alternative_titles": {"en": "One-Punch Man", "ja": "ワンパンマン"},
                        "num_episodes": 12,
                        "media_type": "tv",
                    },
                    "list_status": {"status": "watching", "num_episodes_watched": 6, "score": 8, "is_rewatching": False},
                },
            ],
            "paging": {},
        }
        al_chunk = {
            "data": {
                "User": {"mediaListOptions": {"scoreFormat": "POINT_10"}},
                "MediaListCollection": {
                    "hasNextChunk": False,
                    "lists": [
                        {
                            "isCustomList": False,
                            "entries": [
                                {
                                    "id": 1,
                                    "status": "COMPLETED",
                                    "score": 9,
                                    "recommendationScore": 9.0,
                                    "progress": 25,
                                    "repeat": 0,
                                    "media": {
                                        "id": 16498,
                                        "idMal": 16498,
                                        "episodes": 25,
                                        "format": "TV",
                                        "title": {
                                            "english": "Attack on Titan",
                                            "romaji": "Shingeki no Kyojin",
                                            "native": "進撃の巨人",
                                            "userPreferred": "Shingeki no Kyojin",
                                        },
                                    },
                                },
                                {
                                    "id": 2,
                                    "status": "CURRENT",
                                    "score": 7,
                                    "recommendationScore": 7.0,
                                    "progress": 8,
                                    "repeat": 0,
                                    "media": {
                                        "id": 21087,
                                        "idMal": 30276,
                                        "episodes": 12,
                                        "format": "TV",
                                        "title": {
                                            "english": "One-Punch Man",
                                            "romaji": "One Punch Man",
                                            "native": "ワンパンマン",
                                            "userPreferred": "One Punch Man",
                                        },
                                    },
                                },
                            ],
                        }
                    ],
                },
            }
        }
        mal_mock = AsyncMock(return_value=mal_rows)
        al_mock = AsyncMock(return_value=al_chunk)

        with (
            patch.object(tracker_compare, "db", self.db),
            patch.object(tracker_compare, "users_collection", self.db.users),
            patch.object(tracker_compare, "id_cache_collection", self.db.id_cache),
            patch.object(mal_api, "get_user_anime_list", mal_mock),
            patch.object(anilist_api, "_gql", al_mock),
            patch.object(tracker_compare, "get_kitsu_grant", return_value=None),
        ):
            comp_romaji = await tracker_compare.build_tracker_comparison(user, only_diff=False)
            self.assertEqual(comp_romaji["title_lang"], "romaji")
            self.assertEqual(comp_romaji["total_all_rows"], 2)
            self.assertEqual(comp_romaji["diff_count"], 1)
            self.assertEqual(comp_romaji["in_sync_count"], 1)
            by_key = {r["key"]: r for r in comp_romaji["rows"]}
            self.assertEqual(by_key["mal:16498"]["title"], "Shingeki no Kyojin")
            self.assertEqual(by_key["mal:16498"]["episodes"], 25)
            self.assertEqual(by_key["mal:16498"]["media_format"], "TV")
            self.assertEqual(
                by_key["mal:30276"]["diff_flags"],
                {"status": False, "progress": True, "score": True, "missing": False},
            )

            # Cached multi-language reads avoid upstream calls
            comp_en = await tracker_compare.build_tracker_comparison(user, only_diff=False, title_lang="english")
            self.assertEqual(mal_mock.await_count, 1)
            self.assertEqual(comp_en["rows"][0]["title"], "Attack on Titan")

            comp_ja = await tracker_compare.build_tracker_comparison(user, only_diff=False, title_lang="japanese")
            self.assertEqual(comp_ja["rows"][0]["title"], "ワンパンマン")
            self.assertEqual(comp_ja["rows"][1]["title"], "進撃の巨人")

            # Cross-language search works in Japanese view using an English query
            comp_search = await tracker_compare.build_tracker_comparison(
                user, only_diff=False, title_lang="japanese", search_query="Attack on Titan"
            )
            self.assertEqual([r["key"] for r in comp_search["rows"]], ["mal:16498"])

            # Refresh bypasses cache
            await tracker_compare.build_tracker_comparison(user, only_diff=True, refresh=True)
            self.assertEqual(mal_mock.await_count, 2)

            # Route renders English/Romaji/Japanese options, summary, subtitle, and Refresh
            tc = self.app.test_client()
            with patch("app.routes.ui.routes.owning_user", return_value=user):
                resp = await tc.get("/configure/compare?lang=japanese&only_diff=0")
                self.assertEqual(resp.status_code, 200)
                html = await resp.get_data(as_text=True)
                self.assertIn("進撃の巨人", html)
                self.assertIn("TV · 25 eps", html)
                self.assertIn("Refresh", html)
                self.assertIn('name="lang"', html)
            self.assertIn("Total titles", html)
            self.assertIn("Differences", html)
            self.assertIn("Missing", html)
            self.assertIn("In sync", html)
            self.assertIn("Compare your trackers", html)
            self.assertIn(
                "See where your trackers disagree on status, progress and score. This page only reads your lists; it never changes them.",
                html,
            )
            self.assertIn(
                "Scores are shown on each tracker&#39;s own scale, with a 0–10 conversion in brackets.",
                html.replace("'", "&#39;"),
            )

    async def test_three_trackers_conflicts_missing_insync_and_compare_pairs(self):
        user = self._seed_user(simkl_id="303", simkl_access_token="simkl-tok")
        mal_rows = {
            "data": [
                {
                    "node": {"id": 10, "title": "Synced All", "alternative_titles": {"en": "Synced All"}, "num_episodes": 12, "media_type": "tv"},
                    "list_status": {"status": "completed", "num_episodes_watched": 12, "score": 8, "is_rewatching": False},
                },
                {
                    "node": {"id": 20, "title": "Missing Simkl", "alternative_titles": {"en": "Missing Simkl"}, "num_episodes": 3, "media_type": "movie"},
                    "list_status": {"status": "completed", "num_episodes_watched": 3, "score": 0, "is_rewatching": False},
                },
                {
                    "node": {"id": 30, "title": "Real Conflict", "alternative_titles": {"en": "Real Conflict"}, "num_episodes": 24, "media_type": "tv"},
                    "list_status": {"status": "watching", "num_episodes_watched": 10, "score": 9, "is_rewatching": False},
                },
            ],
            "paging": {},
        }
        al_chunk = {
            "data": {
                "User": {"mediaListOptions": {"scoreFormat": "POINT_10"}},
                "MediaListCollection": {
                    "hasNextChunk": False,
                    "lists": [{
                        "isCustomList": False,
                        "entries": [
                            {"id": 1, "status": "COMPLETED", "score": 8, "recommendationScore": 8.0, "progress": 12, "repeat": 0,
                             "media": {"id": 101, "idMal": 10, "episodes": 12, "format": "TV", "title": {"english": "Synced All", "romaji": "Synced All", "native": "Synced All", "userPreferred": "Synced All"}}},
                            {"id": 2, "status": "COMPLETED", "score": 0, "recommendationScore": 0.0, "progress": 3, "repeat": 0,
                             "media": {"id": 201, "idMal": 20, "episodes": 3, "format": "MOVIE", "title": {"english": "Missing Simkl", "romaji": "Missing Simkl", "native": "Missing Simkl", "userPreferred": "Missing Simkl"}}},
                            {"id": 3, "status": "COMPLETED", "score": 9, "recommendationScore": 9.0, "progress": 24, "repeat": 0,
                             "media": {"id": 301, "idMal": 30, "episodes": 24, "format": "TV", "title": {"english": "Real Conflict", "romaji": "Real Conflict", "native": "Real Conflict", "userPreferred": "Real Conflict"}}},
                        ],
                    }],
                },
            }
        }
        simkl_resp = Mock(
            status_code=200,
            headers={},
            raise_for_status=Mock(),
            json=Mock(return_value={"anime": [
                {"status": "completed", "watched_episodes_count": 12, "user_rating": 8, "show": {"title": "Synced All", "ids": {"simkl": 900, "mal": 10, "anilist": 101}}},
            ]}),
        )
        with (
            patch.object(tracker_compare, "db", self.db),
            patch.object(tracker_compare, "users_collection", self.db.users),
            patch.object(tracker_compare, "id_cache_collection", self.db.id_cache),
            patch.object(mal_api, "get_user_anime_list", AsyncMock(return_value=mal_rows)),
            patch.object(anilist_api, "_gql", AsyncMock(return_value=al_chunk)),
            patch.object(tracker_compare, "get_simkl_library", AsyncMock(return_value=simkl_resp.json.return_value["anime"])),
            patch.object(tracker_compare, "get_kitsu_grant", return_value=None),
        ):
            # Missing Simkl is NOT counted in Differences!
            comp_diff = await tracker_compare.build_tracker_comparison(user, view="diff")
            self.assertEqual(comp_diff["total_all_rows"], 3)
            self.assertEqual(comp_diff["diff_count"], 1)
            self.assertEqual(comp_diff["missing_count"], 1)
            self.assertEqual(comp_diff["in_sync_count"], 1)
            self.assertEqual([r["key"] for r in comp_diff["rows"]], ["mal:30"])
            self.assertEqual(comp_diff["compare_options"], [
                ("", "All trackers"),
                ("mal,anilist", "MAL vs AL"),
                ("mal,simkl", "MAL vs Simkl"),
                ("anilist,simkl", "AL vs Simkl"),
            ])

            # Missing view filters strictly to Missing Simkl
            comp_missing = await tracker_compare.build_tracker_comparison(user, view="missing")
            self.assertEqual([r["key"] for r in comp_missing["rows"]], ["mal:20"])

            # In sync view filters strictly to Synced All
            comp_sync = await tracker_compare.build_tracker_comparison(user, view="in_sync")
            self.assertEqual([r["key"] for r in comp_sync["rows"]], ["mal:10"])

            # Scoping compare="mal,anilist" drops Simkl and promotes Missing Simkl into In sync
            comp_pair = await tracker_compare.build_tracker_comparison(user, view="in_sync", compare="mal,anilist")
            self.assertEqual(comp_pair["trackers"], ["mal", "anilist"])
            self.assertEqual(comp_pair["missing_count"], 0)
            self.assertEqual(comp_pair["in_sync_count"], 2)
            self.assertEqual([r["key"] for r in comp_pair["rows"]], ["mal:20", "mal:10"])

            tc = self.app.test_client()
            with patch("app.routes.ui.routes.owning_user", return_value=user):
                resp = await tc.get("/configure/compare?view=in_sync&compare=mal,anilist")
                self.assertEqual(resp.status_code, 200)
                html = await resp.get_data(as_text=True)
                self.assertIn("Synced All", html)
                self.assertIn("Missing Simkl", html)
                self.assertNotIn("Real Conflict", html)
                self.assertIn("MAL vs AL", html)
