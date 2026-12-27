import tests  # noqa: F401  isort: skip

import asyncio
import unittest
from contextlib import nullcontext
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
from pymongo.errors import DuplicateKeyError

from app.api import simkl
from app.services import db, simkl_library, simkl_membership, simkl_service


class MembershipCollection:
    def __init__(self):
        self.doc = {}

    def create_index(self, *args, **kwargs):
        return "checked_at_1"

    def find_one(self, query):
        return dict(self.doc) if all(self.doc.get(key) == value for key, value in query.items()) else None

    def update_one(self, query, update, *, upsert=False):
        if upsert:
            if self.doc.get("claim_owner"):
                raise DuplicateKeyError("claim is held")
            self.doc["_id"] = query["_id"]
        elif query.get("claim_owner") != self.doc.get("claim_owner"):
            return SimpleNamespace(matched_count=0)
        self.doc.update(update.get("$set", {}))
        for key in update.get("$unset", {}):
            self.doc.pop(key, None)
        return SimpleNamespace(matched_count=1)


def _show(simkl_id, status="watching", **extra):
    return {"status": status, "show": {"title": f"S{simkl_id}", "ids": {"simkl": simkl_id}}, **extra}


def _activities(all_, **anime):
    return {"all": all_, "anime": {"all": all_, **anime}}


class TestMembershipCache(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.collection = MembershipCollection()
        for mocked in (
            patch.object(simkl_library, "_collection", self.collection),
            patch.object(db, "reset_simkl_error_counter"),
        ):
            mocked.start()
            self.addCleanup(mocked.stop)

    def expire(self):
        self.collection.doc["checked_at"] -= timedelta(seconds=60)

    async def test_full_pull_once_then_activities_and_date_from_delta(self):
        first = _activities("2026-11-20T00:00:00Z", watching="2026-11-20T00:00:00Z")
        moved = _activities("2026-11-21T00:00:00Z", watching="2026-11-21T00:00:00Z")
        with (
            patch.object(simkl, "get_activities", AsyncMock(side_effect=[first, first, moved])) as activities,
            patch.object(simkl, "get_user_anime_list", AsyncMock(return_value=[_show(1, seasons=[{"n": 1}])])) as full,
            patch.object(simkl, "get_anime_changes", AsyncMock(return_value=[_show(1, "completed"), _show(2)])) as delta,
        ):
            self.assertEqual(await simkl_membership.get_simkl_membership("uid", "v1"), [{"ids": {"simkl": 1}, "status": "watching"}])
            # Within a minute: no Simkl call at all.
            await simkl_membership.get_simkl_membership("uid", "v1")
            activities.assert_awaited_once_with("v1")
            self.expire()
            await simkl_membership.get_simkl_membership("uid", "v1")  # unchanged: activities only
            self.expire()
            membership = await simkl_membership.get_simkl_membership("uid", "v1")
        full.assert_awaited_once_with("v1")
        delta.assert_awaited_once_with("v1", "2026-11-20T00:00:00Z")
        self.assertEqual(membership, [{"ids": {"simkl": 1}, "status": "completed"}, {"ids": {"simkl": 2}, "status": "watching"}])
        self.assertEqual(self.collection.doc["snapshot"], moved)
        self.assertNotIn("seasons", self.collection.doc["items"][0])
        self.assertNotIn("claim_owner", self.collection.doc)

    async def test_only_other_types_moved_fetches_nothing(self):
        first = _activities("2026-11-20T00:00:00Z", watching="2026-11-20T00:00:00Z")
        movies = {**first, "all": "2026-11-22T00:00:00Z", "movies": {"all": "2026-11-22T00:00:00Z"}}
        with (
            patch.object(simkl, "get_activities", AsyncMock(side_effect=[first, movies])),
            patch.object(simkl, "get_user_anime_list", AsyncMock(return_value=[_show(1)])) as full,
            patch.object(simkl, "get_anime_changes", AsyncMock()) as delta,
        ):
            await simkl_library.get_simkl_library("uid", "v1")
            self.expire()
            await simkl_library.get_simkl_library("uid", "v1")
        full.assert_awaited_once()
        delta.assert_not_awaited()
        self.assertEqual(self.collection.doc["snapshot"]["all"], "2026-11-22T00:00:00Z")

    async def test_removal_uses_ids_only_diff(self):
        first = _activities("2026-11-20T00:00:00Z", removed_from_list="2026-11-01T00:00:00Z")
        removed = _activities("2026-11-21T00:00:00Z", removed_from_list="2026-11-21T00:00:00Z")
        with (
            patch.object(simkl, "get_activities", AsyncMock(side_effect=[first, removed])),
            patch.object(simkl, "get_user_anime_list", AsyncMock(return_value=[_show(1), _show(2)])) as full,
            patch.object(simkl, "get_anime_changes", AsyncMock()) as delta,
            patch.object(simkl, "get_anime_simkl_ids", AsyncMock(return_value={2})) as ids,
        ):
            await simkl_library.get_simkl_library("uid", "v1")
            self.expire()
            items = await simkl_library.get_simkl_library("uid", "v1")
        full.assert_awaited_once()
        delta.assert_not_awaited()
        ids.assert_awaited_once_with("v1")
        self.assertEqual([simkl_library.simkl_id_of(item) for item in items], [2])

    async def test_rating_change_merges_only_listed_shows(self):
        first = _activities("2026-11-20T00:00:00Z", rated_at="2026-11-01T00:00:00Z")
        rated = _activities("2026-11-21T00:00:00Z", rated_at="2026-11-21T00:00:00Z")
        with (
            patch.object(simkl, "get_activities", AsyncMock(side_effect=[first, rated])),
            patch.object(simkl, "get_user_anime_list", AsyncMock(return_value=[_show(1)])),
            patch.object(simkl, "get_anime_rating_changes", AsyncMock(return_value=[_show(1, user_rating=8), _show(9, user_rating=5)])) as ratings,
        ):
            await simkl_library.get_simkl_library("uid", "v1")
            self.expire()
            items = await simkl_library.get_simkl_library("uid", "v1")
        ratings.assert_awaited_once_with("v1", "2026-11-20T00:00:00Z")
        self.assertEqual([(simkl_library.simkl_id_of(i), i.get("user_rating")) for i in items], [(1, 8)])

    async def test_failed_delta_keeps_old_snapshot(self):
        first = _activities("2026-11-20T00:00:00Z", watching="a")
        moved = _activities("2026-11-21T00:00:00Z", watching="b")
        request = httpx.Request("GET", "https://api.simkl.com/sync/all-items/anime")
        with (
            patch.object(simkl, "get_activities", AsyncMock(side_effect=[first, moved, moved])),
            patch.object(simkl, "get_user_anime_list", AsyncMock(return_value=[_show(1)])),
            patch.object(simkl, "get_anime_changes", AsyncMock(side_effect=[httpx.ConnectError("offline", request=request), [_show(2)]])) as delta,
        ):
            await simkl_library.get_simkl_library("uid", "v1")
            self.expire()
            with self.assertRaises(httpx.ConnectError):
                await simkl_library.get_simkl_library("uid", "v1")
            self.assertEqual(self.collection.doc["snapshot"], first)
            self.expire()
            await simkl_library.get_simkl_library("uid", "v1")
        self.assertEqual([call.args[1] for call in delta.await_args_list], ["2026-11-20T00:00:00Z"] * 2)
        self.assertEqual(self.collection.doc["snapshot"], moved)

    async def test_two_workers_coalesce_cold_probe(self):
        claimed, publish = asyncio.Event(), asyncio.Event()

        async def activities(_):
            claimed.set()
            await publish.wait()
            return _activities("2026-11-21T00:00:00Z")

        with (
            patch.object(simkl, "get_activities", AsyncMock(side_effect=activities)) as probe,
            patch.object(simkl, "get_user_anime_list", AsyncMock(return_value=[])) as full,
        ):
            first = asyncio.create_task(simkl_membership.get_simkl_membership("uid", "v1"))
            await claimed.wait()
            second = asyncio.create_task(simkl_membership.get_simkl_membership("uid", "v1"))
            await asyncio.sleep(0)
            publish.set()
            self.assertEqual(await asyncio.gather(first, second), [[], []])
        probe.assert_awaited_once()
        full.assert_awaited_once()

    async def test_quota_skips_and_transient_activities_failure_falls_back(self):
        request = httpx.Request("GET", "https://api.simkl.com/sync/activities")
        failed = httpx.Response(429, request=request, json={"error": "user_limit_exceeded"})
        user = {"uid": "uid", "simkl_access_token": "v1"}
        with (
            patch.object(
                simkl,
                "get_activities",
                AsyncMock(
                    side_effect=[
                        httpx.HTTPStatusError("rate limited", request=request, response=failed),
                        httpx.ConnectError("offline", request=request),
                        httpx.ConnectError("offline", request=request),
                    ]
                ),
            ),
            patch.object(simkl, "get_user_anime_list", AsyncMock(return_value=[_show(1)])) as full,
            patch.object(simkl, "sync_history", AsyncMock()) as history,
        ):
            result = await simkl_service.sync_simkl_result(user, "1", None, None, 1, "series", False)
            self.assertEqual((result.status, result.reason), ("skipped", "rate limited"))
            full.assert_not_awaited()
            history.assert_not_awaited()
            # Activities down and nothing cached: one full pull, but no snapshot to anchor deltas.
            await simkl_membership.get_simkl_membership("uid", "v1")
            full.assert_awaited_once_with("v1")
            self.assertNotIn("snapshot", self.collection.doc)
            # Still down: serve what we have instead of pulling again.
            self.expire()
            await simkl_membership.get_simkl_membership("uid", "v1")
            full.assert_awaited_once()

    async def test_delta_rate_limit_skips_instead_of_failing(self):
        first = _activities("2026-11-20T00:00:00Z", watching="2026-11-20T00:00:00Z")
        moved = _activities("2026-11-21T00:00:00Z", watching="2026-11-21T00:00:00Z")
        request = httpx.Request("GET", "https://api.simkl.com/sync/all-items/anime")
        limited = httpx.Response(429, request=request, json={"error": "user_limit_exceeded"})
        user = {"uid": "uid", "simkl_access_token": "v1"}
        with (
            patch.object(simkl, "get_activities", AsyncMock(side_effect=[first, moved])),
            patch.object(simkl, "get_user_anime_list", AsyncMock(return_value=[_show(1)])),
            patch.object(
                simkl,
                "get_anime_changes",
                AsyncMock(side_effect=httpx.HTTPStatusError("rate limited", request=request, response=limited)),
            ),
            patch.object(simkl, "sync_history", AsyncMock()) as history,
        ):
            await simkl_library.get_simkl_library("uid", "v1")
            self.expire()
            result = await simkl_service.sync_simkl_result(user, "1", None, None, 1, "series", False)
        self.assertEqual((result.status, result.reason), ("skipped", "rate limited"))
        self.assertEqual(self.collection.doc["snapshot"], first)
        history.assert_not_awaited()

    def test_items_with_status(self):
        items = [_show(1, "watching"), _show(2, "dropped"), _show(3, "plantowatch")]
        self.assertEqual([simkl_library.simkl_id_of(i) for i in simkl_library.items_with_status(items, "notinteresting")], [2])
        self.assertEqual([simkl_library.simkl_id_of(i) for i in simkl_library.items_with_status(items, "bogus")], [1])
        self.assertEqual(len(simkl_library.items_with_status(items, None)), 3)

    async def test_completion_write_is_spaced_after_history(self):
        user = {"uid": "uid", "simkl_access_token": "v1"}
        with (
            patch.object(simkl, "sync_history", AsyncMock(return_value=True)),
            patch.object(simkl, "add_to_list", AsyncMock(return_value=True)) as add,
            patch.object(simkl_service, "simkl_write_lease", return_value=nullcontext()),
            patch.object(simkl_service.asyncio, "sleep", AsyncMock()) as delay,
        ):
            result = await simkl_service.sync_simkl_result(user, "1", None, None, 1, "movie", True)
        self.assertEqual(result.status, "ok")
        delay.assert_awaited_once_with(1.1)
        add.assert_awaited_once()


class TestStatusAliases(unittest.IsolatedAsyncioTestCase):
    async def test_filtered_lookup_falls_back_and_normalizes_both_fields(self):
        request_paths = []

        def send(request):
            request_paths.append(request.url.path)
            if request.url.path.endswith("/dropped"):
                return httpx.Response(404)
            return httpx.Response(200, json={"anime": [{"status": "notinteresting", "list": "notinteresting"}]})

        client = httpx.AsyncClient(transport=httpx.MockTransport(send))
        self.addAsyncCleanup(client.aclose)
        with patch.object(simkl, "get_client", return_value=client):
            items = await simkl.get_user_anime_list("v1", "notinteresting")
        self.assertEqual(request_paths, ["/sync/all-items/anime/dropped", "/sync/all-items/anime/notinteresting"])
        self.assertEqual(items, [{"status": "dropped", "list": "dropped"}])
