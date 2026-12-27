import tests  # noqa: F401  isort: skip

import asyncio
import unittest
from contextlib import ExitStack
from copy import deepcopy
from datetime import UTC, datetime
from unittest.mock import AsyncMock, Mock, patch

import mongomock

from app.api import anilist as anilist_api
from app.api import kitsu as kitsu_api
from app.api import mal as mal_api
from app.factory import create_app
from app.routes.auth.tracker_transfers import invalidate_transfer_caches
from app.services import tracker_compare
from app.services.db.account_cleanup import clear_deleted_account
from app.services.db.kitsu_grants import invalidate_kitsu_cache
from app.services.db.watchlist import invalidate_user_watchlist_cache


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


def _mal_row(mal_id: int, title: str, *, status: str = "watching", progress: int = 0, score: int = 0, is_rewatching: bool = False) -> dict:
    return {
        "node": {"id": mal_id, "title": title, "alternative_titles": {"en": title}},
        "list_status": {
            "status": status,
            "num_episodes_watched": progress,
            "score": score,
            "is_rewatching": is_rewatching,
        },
    }


def _al_entry(al_id: int, mal_id: int | None, title: str, *, status: str = "CURRENT", progress: int = 0, score: float = 0, rec_score: float = 0) -> dict:
    return {
        "id": al_id * 10,
        "status": status,
        "score": score,
        "recommendationScore": rec_score,
        "progress": progress,
        "repeat": 0,
        "media": {
            "id": al_id,
            "idMal": mal_id,
            "episodes": 12,
            "format": "TV",
            "title": {"english": title, "userPreferred": title, "romaji": title, "native": title},
        },
    }


def _kitsu_entry(kitsu_id: int, title: str, *, status: str = "current", progress: int = 0, rating_twenty: int | None = None, reconsuming: bool = False) -> dict:
    return {
        "id": str(kitsu_id + 10000),
        "kitsu_id": str(kitsu_id),
        "status": status,
        "progress": progress,
        "ratingTwenty": rating_twenty,
        "reconsuming": reconsuming,
        "anime": {"canonicalTitle": title, "titles": {"en": title}},
    }


def _simkl_item(mal_id: int | None, al_id: int | None, title: str, *, status: str = "watching", progress: int = 0, user_rating=None, simkl_id: int = 500) -> dict:
    return {
        "status": status,
        "watched_episodes_count": progress,
        "user_rating": user_rating,
        "show": {
            "title": title,
            "ids": {
                "simkl": simkl_id,
                **({"mal": mal_id} if mal_id else {}),
                **({"anilist": al_id} if al_id else {}),
            },
        },
    }


class TestComparePage(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.app = create_app()
        self.db = mongomock.MongoClient().db
        # Compare reads MAL through the refreshing token helper; hand back the stored token.
        db_ref = self.db

        async def _mal_token(uid, force=False):
            doc = db_ref.users.find_one({"uid": uid}) or {}
            return doc.get("mal_access_token")

        mal_patch = patch("app.services.db.get_or_refresh_mal_token", _mal_token)
        mal_patch.start()
        self.addCleanup(mal_patch.stop)

    def _base_user(self, **overrides) -> dict:
        user = {
            "uid": "user_10",
            "name": "MalUser",
            "mal_id": "101",
            "mal_access_token": "mal-tok",
            "anilist_id": "202",
            "anilist_token": "al-tok",
            "simkl_id": "303",
            "simkl_access_token": "simkl-tok",
            "kitsu_link_id": "klink-1",
            "kitsu_user_id": "404",
            "last_profile_sync": datetime.now(UTC).replace(tzinfo=None),
        }
        user.update(overrides)
        self.db.users.delete_many({"uid": user["uid"]})
        self.db.users.insert_one(dict(user))
        return user

    async def test_complete_paginated_reads_over_500_and_second_chunk_matching(self):
        user = self._base_user()
        del user["simkl_access_token"], user["simkl_id"], user["kitsu_link_id"], user["kitsu_user_id"]
        self.db.users.replace_one({"uid": "user_10"}, dict(user))

        # MAL returns 502 items across 2 offset pages; item #501 is MAL id 6501
        mal_page1 = [_mal_row(1000 + i, f"Show {i}", status="completed", progress=12, score=8) for i in range(500)]
        mal_page2 = [
            _mal_row(6501, "Past Page Show", status="watching", progress=4, score=9),
            _mal_row(6502, "MAL Only Show", status="plan_to_watch", progress=0, score=0),
        ]
        mal_calls = []

        async def _fake_mal_list(token, status="", limit=100, offset=0, fields=None):
            mal_calls.append((offset, limit, fields))
            if offset == 0:
                return {"data": mal_page1, "paging": {"next": "https://api.myanimelist.net/v2/...&offset=500"}}
            return {"data": mal_page2, "paging": {}}

        # AniList returns 2 chunks (chunk 1 agrees with page1, chunk 2 disagrees on score for #6501 + adds AniList-only via id)
        al_chunks = []

        async def _fake_al_gql(token, query, variables=None):
            chunk = (variables or {}).get("chunk", 1)
            al_chunks.append(chunk)
            if chunk == 1:
                entries = [_al_entry(2000 + i, 1000 + i, f"Show {i}", status="COMPLETED", progress=12, score=8, rec_score=8.0) for i in range(500)]
                return {
                    "data": {
                        "User": {"mediaListOptions": {"scoreFormat": "POINT_10"}},
                        "MediaListCollection": {"hasNextChunk": True, "lists": [{"isCustomList": False, "entries": entries}]},
                    }
                }
            return {
                "data": {
                    "MediaListCollection": {
                        "hasNextChunk": False,
                        "lists": [
                            {
                                "isCustomList": False,
                                "entries": [
                                    _al_entry(9501, 6501, "Past Page Show", status="CURRENT", progress=4, score=7, rec_score=7.0),
                                ],
                            }
                        ],
                    }
                }
            }

        with (
            patch.object(tracker_compare, "db", self.db),
            patch.object(tracker_compare, "users_collection", self.db.users),
            patch.object(tracker_compare, "id_cache_collection", self.db.id_cache),
            patch.object(mal_api, "get_user_anime_list", AsyncMock(side_effect=_fake_mal_list)),
            patch.object(anilist_api, "_gql", AsyncMock(side_effect=_fake_al_gql)),
            patch.object(tracker_compare, "get_kitsu_grant", return_value=None),
        ):
            comp = await tracker_compare.build_tracker_comparison(user, only_diff=True)
            self.assertEqual([c[0] for c in mal_calls], [0, 500])
            self.assertIn("is_rewatching", mal_calls[0][2])
            self.assertEqual(al_chunks, [1, 2])
            self.assertEqual(comp["incomplete_trackers"], [])
            # 500 agreeing rows hidden under only_diff=True; #6501 (score diff 9 vs 7) remains in diff and #6502 (MAL only) is in missing!
            self.assertEqual([r["key"] for r in comp["rows"]], ["mal:6501"])
            comp_missing = await tracker_compare.build_tracker_comparison(user, view="missing")
            self.assertEqual([r["key"] for r in comp_missing["rows"]], ["mal:6502"])

            # With only_diff=False, pagination caps at 50 rows across 502 total rows (11 pages)
            comp_all_p1 = await tracker_compare.build_tracker_comparison(user, only_diff=False, page=1)
            self.assertEqual(comp_all_p1["total_rows"], 502)
            self.assertEqual(len(comp_all_p1["rows"]), 50)
            comp_all_p11 = await tracker_compare.build_tracker_comparison(user, only_diff=False, page=11)
            self.assertEqual(len(comp_all_p11["rows"]), 2)

    async def test_incomplete_and_malformed_vs_genuine_empty_lists(self):
        user = self._base_user()
        del user["kitsu_link_id"], user["kitsu_user_id"], user["anilist_token"], user["anilist_id"]
        self.db.users.replace_one({"uid": "user_10"}, dict(user))

        mal_rows = {"data": [_mal_row(1, "Shared Show", status="watching", progress=2, score=8)], "paging": {}}

        async def _library(_uid, _token, **_kwargs):
            if isinstance(simkl_mode["resp"], Exception):
                raise simkl_mode["resp"]
            return simkl_mode["resp"]

        simkl_mode = {"resp": ValueError("unexpected shape")}

        with (
            patch.object(tracker_compare, "db", self.db),
            patch.object(tracker_compare, "users_collection", self.db.users),
            patch.object(tracker_compare, "id_cache_collection", self.db.id_cache),
            patch.object(mal_api, "get_user_anime_list", AsyncMock(return_value=mal_rows)),
            patch.object(tracker_compare, "get_simkl_library", AsyncMock(side_effect=_library)),
            patch.object(tracker_compare, "get_kitsu_grant", return_value=None),
        ):
            # 1. A failed Simkl read marks Simkl incomplete and does NOT report MAL item as missing from Simkl
            comp_bad = await tracker_compare.build_tracker_comparison(user, only_diff=True)
            self.assertEqual(comp_bad["incomplete_trackers"], ["simkl"])
            self.assertEqual(comp_bad["rows"], [])

            # 2. A malformed Simkl row marks Simkl incomplete
            self.db.tracker_compare_cache.delete_many({})
            simkl_mode["resp"] = [{}]
            comp_trunc = await tracker_compare.build_tracker_comparison(user, only_diff=True)
            self.assertEqual(comp_trunc["incomplete_trackers"], ["simkl"])
            self.assertEqual(comp_trunc["rows"], [])

            # 3. An empty Simkl library IS a complete empty list -> Shared Show IS missing from Simkl!
            self.db.tracker_compare_cache.delete_many({})
            simkl_mode["resp"] = []
            comp_empty = await tracker_compare.build_tracker_comparison(user, view="missing")
            self.assertEqual(comp_empty["incomplete_trackers"], [])
            self.assertEqual([r["key"] for r in comp_empty["rows"]], ["mal:1"])

        # 4. Partial Kitsu & AniList GraphQL error on chunk 2 mark incomplete without marking titles missing
        user_ak = self._base_user()
        del user_ak["mal_access_token"], user_ak["mal_id"], user_ak["simkl_access_token"], user_ak["simkl_id"]
        self.db.users.replace_one({"uid": "user_10"}, dict(user_ak))
        self.db.tracker_compare_cache.delete_many({})

        async def _al_err_chunk2(_t, _q, variables=None):
            if (variables or {}).get("chunk") == 1:
                return {"data": {"MediaListCollection": {"hasNextChunk": True, "lists": [{"isCustomList": False, "entries": [_al_entry(50, 50, "Show 50")]}]}}}
            return {"errors": [{"message": "Chunk 2 failure"}], "data": None}

        with (
            patch.object(tracker_compare, "db", self.db),
            patch.object(tracker_compare, "users_collection", self.db.users),
            patch.object(tracker_compare, "id_cache_collection", self.db.id_cache),
            patch.object(anilist_api, "_gql", AsyncMock(side_effect=_al_err_chunk2)),
            patch.object(
                tracker_compare,
                "call_with_kitsu_token",
                AsyncMock(return_value=kitsu_api.LibraryResult([_kitsu_entry(500, "Kitsu Item")], complete=False)),
            ),
            patch.object(tracker_compare, "get_kitsu_grant", return_value={"link_id": "klink-1", "token_expired": False}),
        ):
            self.db.fribb_mappings.insert_one({"kitsu_id": "500", "mal_id": "500"})
            comp_ak = await tracker_compare.build_tracker_comparison(user_ak, only_diff=True)
            self.assertEqual(comp_ak["incomplete_trackers"], ["anilist", "kitsu"])
            self.assertEqual(comp_ak["rows"], [])

    async def test_rewatch_equivalence_scores_and_unrated_rules(self):
        user = self._base_user()
        # Cross-ID mappings for Kitsu and AniList-only fallback
        self.db.fribb_mappings.insert_many(
            [
                {"kitsu_id": "701", "mal_id": "101", "anilist_id": "201"},  # Equivalent across MAL, AniList(POINT_100), Kitsu, Simkl
                {"kitsu_id": "702", "mal_id": "102", "anilist_id": "202"},  # Raw rewatching display & rewatch vs watching diff
                {"kitsu_id": "703", "anilist_id": "203"},                   # AniList REPEATING(ep3) vs Simkl completed(ep12) -> agrees!
                {"anilist_id": "204"},                                      # AniList REPEATING(ep3) vs Simkl watching(ep3) -> differs!
                {"anilist_id": "205"},                                      # AniList POINT_3 score=0 vs Simkl None -> Unrated agrees!
                {"mal_id": "106", "anilist_id": "206"},                     # Unrated vs score 8 -> differs!
            ]
        )

        # We'll test in two scenarios: (A) POINT_100 across MAL/AniList/Kitsu/Simkl; (B) POINT_3 unrated vs null Simkl
        mal_rows = {
            "data": [
                _mal_row(101, "Agree Equivalent", status="watching", progress=5, score=8),
                _mal_row(102, "Rewatch Vs Watching", status="watching", progress=4, score=7, is_rewatching=False),
                _mal_row(106, "Unrated Vs Rated", status="completed", progress=12, score=0),
            ],
            "paging": {},
        }
        al_chunk = {
            "data": {
                "User": {"mediaListOptions": {"scoreFormat": "POINT_100"}},
                "MediaListCollection": {
                    "hasNextChunk": False,
                    "lists": [
                        {
                            "isCustomList": False,
                            "entries": [
                                _al_entry(201, 101, "Agree Equivalent", status="CURRENT", progress=5, score=80, rec_score=8.0),
                                _al_entry(202, 102, "Rewatch Vs Watching", status="REPEATING", progress=4, score=70, rec_score=7.0),
                                _al_entry(206, 106, "Unrated Vs Rated", status="COMPLETED", progress=12, score=80, rec_score=8.0),
                            ],
                        }
                    ],
                },
            }
        }
        kitsu_entries = kitsu_api.LibraryResult(
            [
                _kitsu_entry(701, "Agree Equivalent", status="current", progress=5, rating_twenty=16),
                _kitsu_entry(702, "Rewatch Vs Watching", status="current", progress=4, rating_twenty=14, reconsuming=True),
                _kitsu_entry(706, "Unrated Vs Rated", status="completed", progress=12, rating_twenty=16),
            ],
            complete=True,
        )
        # Exclude Kitsu-only/Simkl missing noise by checking specific rows directly
        simkl_resp = Mock(
            status_code=200,
            headers={},
            raise_for_status=Mock(),
            json=Mock(
                return_value={
                    "anime": [
                        _simkl_item(101, 201, "Agree Equivalent", status="watching", progress=5, user_rating=8),
                        _simkl_item(102, 202, "Rewatch Vs Watching", status="watching", progress=4, user_rating=7),
                        _simkl_item(106, 206, "Unrated Vs Rated", status="completed", progress=12, user_rating=8),
                    ]
                }
            ),
        )
        # Ensure Kitsu entry 706 maps to mal:106 too
        self.db.fribb_mappings.insert_one({"kitsu_id": "706", "mal_id": "106", "anilist_id": "206"})

        with (
            patch.object(tracker_compare, "db", self.db),
            patch.object(tracker_compare, "users_collection", self.db.users),
            patch.object(tracker_compare, "id_cache_collection", self.db.id_cache),
            patch.object(mal_api, "get_user_anime_list", AsyncMock(return_value=mal_rows)),
            patch.object(anilist_api, "_gql", AsyncMock(return_value=al_chunk)),
            patch.object(tracker_compare, "get_simkl_library", AsyncMock(return_value=simkl_resp.json.return_value["anime"])),
            patch.object(tracker_compare, "call_with_kitsu_token", AsyncMock(return_value=kitsu_entries)),
            patch.object(tracker_compare, "get_kitsu_grant", return_value={"link_id": "klink-1", "token_expired": False}),
        ):
            comp = await tracker_compare.build_tracker_comparison(user, only_diff=False)
            by_key = {r["key"]: r for r in comp["rows"]}
            # Agree Equivalent is NOT a difference and formats POINT_100 + Kitsu ratingTwenty with brackets
            self.assertFalse(by_key["mal:101"]["has_difference"])
            self.assertEqual(by_key["mal:101"]["entries"]["mal"].score_display, "8")
            self.assertEqual(by_key["mal:101"]["entries"]["anilist"].score_display, "80 (8)")
            self.assertEqual(by_key["mal:101"]["entries"]["kitsu"].score_display, "16 (8)")
            self.assertEqual(by_key["mal:101"]["entries"]["simkl"].score_display, "8")

            # Rewatch Vs Watching IS a difference and displays "rewatching" on AniList and Kitsu
            self.assertTrue(by_key["mal:102"]["has_difference"])
            self.assertEqual(by_key["mal:102"]["entries"]["anilist"].raw_status, "rewatching")
            self.assertEqual(by_key["mal:102"]["entries"]["kitsu"].raw_status, "rewatching")

            # Unrated on MAL vs 8 elsewhere IS a difference and shows "Unrated"
            self.assertTrue(by_key["mal:106"]["has_difference"])
            self.assertEqual(by_key["mal:106"]["entries"]["mal"].score_display, "Unrated")

        # Scenario B: AniList POINT_3 + REPEATING vs Simkl completed vs Simkl watching
        user_as = self._base_user()
        del user_as["mal_access_token"], user_as["mal_id"], user_as["kitsu_link_id"], user_as["kitsu_user_id"]
        self.db.users.replace_one({"uid": "user_10"}, dict(user_as))
        self.db.tracker_compare_cache.delete_many({})

        al_point3 = {
            "data": {
                "User": {"mediaListOptions": {"scoreFormat": "POINT_3"}},
                "MediaListCollection": {
                    "hasNextChunk": False,
                    "lists": [
                        {
                            "isCustomList": False,
                            "entries": [
                                _al_entry(203, None, "Rewatch Vs Simkl Completed", status="REPEATING", progress=3, score=3, rec_score=10.0),
                                _al_entry(204, None, "Rewatch Vs Simkl Watching", status="REPEATING", progress=3, score=3, rec_score=10.0),
                                _al_entry(205, None, "Point3 Zero Unrated", status="COMPLETED", progress=12, score=0, rec_score=0),
                            ],
                        }
                    ],
                },
            }
        }
        simkl_b = Mock(
            status_code=200,
            headers={},
            raise_for_status=Mock(),
            json=Mock(
                return_value={
                    "anime": [
                        _simkl_item(None, 203, "Rewatch Vs Simkl Completed", status="completed", progress=12, user_rating=10),
                        _simkl_item(None, 204, "Rewatch Vs Simkl Watching", status="watching", progress=3, user_rating=10),
                        _simkl_item(None, 205, "Point3 Zero Unrated", status="completed", progress=12, user_rating=None),
                    ]
                }
            ),
        )
        with (
            patch.object(tracker_compare, "db", self.db),
            patch.object(tracker_compare, "users_collection", self.db.users),
            patch.object(tracker_compare, "id_cache_collection", self.db.id_cache),
            patch.object(anilist_api, "_gql", AsyncMock(return_value=al_point3)),
            patch.object(tracker_compare, "get_simkl_library", AsyncMock(return_value=simkl_b.json.return_value["anime"])),
            patch.object(tracker_compare, "get_kitsu_grant", return_value=None),
        ):
            comp_b = await tracker_compare.build_tracker_comparison(user_as, only_diff=False)
            by_b = {r["key"]: r for r in comp_b["rows"]}
            # AniList REPEATING(ep3) vs Simkl completed(ep12) -> NOT a difference
            self.assertFalse(by_b["anilist:203"]["has_difference"])
            # AniList REPEATING(ep3) vs Simkl watching(ep3) -> IS a difference
            self.assertTrue(by_b["anilist:204"]["has_difference"])
            # POINT_3 score 0 + Simkl None both show Unrated and agree (NOT a difference)
            self.assertEqual(by_b["anilist:205"]["entries"]["anilist"].score_display, "Unrated")
            self.assertEqual(by_b["anilist:205"]["entries"]["simkl"].score_display, "Unrated")
            self.assertFalse(by_b["anilist:205"]["has_difference"])

    async def test_cache_invalidation_inflight_relink_route_auth_and_no_writes(self):
        user = self._base_user()
        del user["simkl_access_token"], user["simkl_id"], user["kitsu_link_id"], user["kitsu_user_id"]
        self.db.users.replace_one({"uid": "user_10"}, dict(user))

        # 1. In-flight relink discards result and does NOT write old account's cache
        async def _slow_mal_with_relink(token, **_kw):
            # Simulate user relinking MAL account mid-flight to mal_id=999
            self.db.users.update_one({"uid": "user_10"}, {"$set": {"mal_id": "999"}})
            await asyncio.sleep(0)
            return {"data": [_mal_row(1, "Old Account Show")], "paging": {}}

        with (
            patch.object(tracker_compare, "db", self.db),
            patch.object(tracker_compare, "users_collection", self.db.users),
            patch.object(tracker_compare, "id_cache_collection", self.db.id_cache),
            patch.object(mal_api, "get_user_anime_list", AsyncMock(side_effect=_slow_mal_with_relink)),
            patch.object(anilist_api, "_gql", AsyncMock(return_value={"data": {"MediaListCollection": {"hasNextChunk": False, "lists": []}}})),
            patch.object(tracker_compare, "get_kitsu_grant", return_value=None),
        ):
            comp_relink = await tracker_compare.build_tracker_comparison(user, only_diff=False)
            self.assertIn("mal", comp_relink["incomplete_trackers"])
            self.assertEqual(self.db.tracker_compare_cache.count_documents({"tracker": "mal"}), 0)

        # 2. Unlink, transfer, and account deletion clean tracker_compare_cache
        self.db.tracker_compare_cache.insert_many(
            [
                {"key": "user_10:mal:mal:999", "uid": "user_10", "tracker": "mal"},
                {"key": "user_10:kitsu:kitsu:k1", "uid": "user_10", "tracker": "kitsu"},
                {"key": "user_10:simkl:simkl:303", "uid": "user_10", "tracker": "simkl"},
            ]
        )
        with patch("app.services.db.kitsu_grants.db", self.db):
            invalidate_kitsu_cache("user_10", "k1")
        self.assertEqual(self.db.tracker_compare_cache.count_documents({"tracker": "kitsu"}), 0)

        with patch("app.services.db.watchlist.db", self.db):
            invalidate_user_watchlist_cache("user_10")
        self.assertEqual(self.db.tracker_compare_cache.count_documents({}), 0)

        self.db.tracker_compare_cache.insert_one({"key": "user_10:mal:mal:999", "uid": "user_10", "tracker": "mal"})
        with patch("app.routes.auth.tracker_transfers.db", self.db):
            invalidate_transfer_caches({"uid": "user_10"})
        self.assertEqual(self.db.tracker_compare_cache.count_documents({}), 0)

        self.db.tracker_compare_cache.insert_one({"key": "user_10:mal:mal:999", "uid": "user_10", "tracker": "mal"})
        clear_deleted_account(self.db, "user_10", ["user_10"])
        self.assertEqual(self.db.tracker_compare_cache.count_documents({}), 0)

        # 3. Route owner auth check, configure link visibility, exact texts, and ZERO writes
        user = self._base_user()
        write_mocks = [
            patch("app.api.mal.update_watch_status", AsyncMock()),
            patch("app.api.anilist.save_entry", AsyncMock()),
            patch("app.api.simkl.scrobble", AsyncMock()),
            patch("app.api.simkl.sync_history", AsyncMock()),
            patch("app.api.simkl.add_to_list", AsyncMock()),
            patch("app.api.kitsu.create_entry", AsyncMock()),
            patch("app.api.kitsu.update_entry", AsyncMock()),
        ]
        with ExitStack() as stack:
            mock_objs = [stack.enter_context(m) for m in write_mocks]
            stack.enter_context(patch.object(tracker_compare, "db", self.db))
            stack.enter_context(patch.object(tracker_compare, "users_collection", self.db.users))
            stack.enter_context(patch.object(tracker_compare, "id_cache_collection", self.db.id_cache))
            stack.enter_context(patch.object(mal_api, "get_user_anime_list", AsyncMock(return_value={"data": [], "paging": {}})))
            stack.enter_context(patch.object(anilist_api, "_gql", AsyncMock(return_value={"data": {"MediaListCollection": {"hasNextChunk": False, "lists": []}}})))
            stack.enter_context(patch.object(tracker_compare, "get_simkl_library", AsyncMock(return_value=[])))
            stack.enter_context(patch.object(tracker_compare, "call_with_kitsu_token", AsyncMock(return_value=kitsu_api.LibraryResult([], complete=True))))
            stack.enter_context(patch.object(tracker_compare, "get_kitsu_grant", return_value={"link_id": "klink-1", "token_expired": False}))

            tc = self.app.test_client()
            unauth = await tc.get("/configure/compare")
            self.assertEqual(unauth.status_code, 302)

            with patch("app.routes.ui.routes.owning_user", return_value=user):
                page = await tc.get("/configure/compare")
                self.assertEqual(page.status_code, 200)
                self.assertIn("no-store", page.headers["Cache-Control"])
                html = await page.get_data(as_text=True)
                self.assertIn("Compare your trackers", html)
                self.assertIn("See where your trackers disagree on status, progress and score. This page only reads your lists; it never changes them.", html)
                self.assertIn("Scores are shown on each tracker's own scale, with a 0–10 conversion in brackets.", html)
                self.assertIn("Only differences", html)

            # Configure page shows Compare trackers link for >= 2 connected trackers, hides for 1
            with (
                patch("app.services.db.users.users_collection", self.db.users),
                patch("app.routes.auth.access.owns_account", return_value=True),
                patch("app.routes.ui.routes.owns_account", return_value=True),
                patch("app.routes.ui.routes.get_kitsu_grant", return_value={"link_id": "klink-1", "token_expired": False}),
                patch("app.routes.ui.routes.grants", return_value=Mock(find_one=Mock(return_value=None))),
                patch("app.routes.ui.routes.session", {"user": {"uid": "user_10"}}),
            ):
                cfg = await tc.get("/user_10/configure")
                self.assertIn("Compare trackers", await cfg.get_data(as_text=True))

            for wm in mock_objs:
                wm.assert_not_awaited()
                wm.assert_not_called()

    async def test_title_languages_cross_page_search_refresh_and_diff_flags(self):
        user = self._base_user(title_language="romaji")
        del user["simkl_access_token"], user["simkl_id"], user["kitsu_link_id"], user["kitsu_user_id"]
        self.db.users.replace_one({"uid": "user_10"}, dict(user))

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
            # Defaults to user's title_language ('romaji')
            comp_romaji = await tracker_compare.build_tracker_comparison(user, only_diff=False)
            self.assertEqual(comp_romaji["title_lang"], "romaji")
            self.assertEqual(comp_romaji["total_all_rows"], 2)
            self.assertEqual(comp_romaji["diff_count"], 1)
            self.assertEqual(comp_romaji["in_sync_count"], 1)
            by_romaji = {r["key"]: r for r in comp_romaji["rows"]}
            self.assertEqual(by_romaji["mal:16498"]["title"], "Shingeki no Kyojin")
            self.assertEqual(by_romaji["mal:16498"]["episodes"], 25)
            self.assertEqual(by_romaji["mal:16498"]["media_format"], "TV")
            self.assertEqual(by_romaji["mal:30276"]["diff_flags"], {"status": False, "progress": True, "score": True, "missing": False})

            # Served from v2 cache cleanly in English and Japanese without refetching APIs
            comp_en = await tracker_compare.build_tracker_comparison(user, only_diff=False, title_lang="english")
            self.assertEqual(mal_mock.await_count, 1)
            self.assertEqual(comp_en["rows"][0]["title"], "Attack on Titan")

            comp_ja = await tracker_compare.build_tracker_comparison(user, only_diff=False, title_lang="japanese")
            self.assertEqual(comp_ja["rows"][0]["title"], "ワンパンマン")
            self.assertEqual(comp_ja["rows"][1]["title"], "進撃の巨人")

            # Searching by English finds the row even when viewing in Japanese
            comp_search = await tracker_compare.build_tracker_comparison(
                user, only_diff=False, title_lang="japanese", search_query="Attack on Titan"
            )
            self.assertEqual([r["key"] for r in comp_search["rows"]], ["mal:16498"])

            # refresh=True bypasses cache and re-reads trackers
            await tracker_compare.build_tracker_comparison(user, only_diff=True, refresh=True)
            self.assertEqual(mal_mock.await_count, 2)

            # Route renders language options, metadata subtitle, and Refresh button
            tc = self.app.test_client()
            with patch("app.routes.ui.routes.owning_user", return_value=user):
                resp = await tc.get("/configure/compare?lang=japanese&only_diff=0")
                self.assertEqual(resp.status_code, 200)
                html = await resp.get_data(as_text=True)
                self.assertIn("進撃の巨人", html)
                self.assertIn("TV · 25 eps", html)
                self.assertIn("Refresh", html)
                self.assertIn('name="lang"', html)
