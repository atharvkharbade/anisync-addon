"""Fake ID lookup services and an in-memory database, shared by the ID matching tests."""

import tests  # noqa: F401  isort: skip

import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import mongomock

from app.lib.id_resolver import answers, remote, resolvers
from app.lib.id_resolver.constants import ANIZP_API, ARM_API, MALSYNC_API
from app.routes.meta import fetchers
from app.services import db as db_package
from app.services.db import ids as db_ids
from app.services.poster import id_resolver as poster_ids

RIGHT = {"kitsu": 100, "myanimelist": 200, "anilist": 300}
WRONG = {"kitsu": 999, "myanimelist": 998, "anilist": 997}
WRONG_ANIZP = {"kitsu_id": 999, "mal_id": 998, "anilist_id": 997, "imdb_id": "tt0000001"}


class Base(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = mongomock.MongoClient()["anisync_test"]
        self.arm = self.anizp = self.malsync = None
        self.kitsu_mappings = []
        self.requests = []
        self.client = MagicMock(get=AsyncMock(side_effect=self.answer))
        for target, name, value in (
            (db_ids, "id_cache_collection", self.db.id_cache),
            (db_ids, "id_fallback_misses_collection", self.db.id_fallback_misses),
            (resolvers, "id_cache_collection", self.db.id_cache),
            (resolvers, "id_fallback_misses_collection", self.db.id_fallback_misses),
            (resolvers, "db", self.db),
            (db_ids, "db", self.db),
            (resolvers, "get_client", lambda: self.client),
            (fetchers, "get_client", lambda: self.client),
            (poster_ids, "get_client", lambda: self.client),
            (poster_ids, "id_cache_collection", self.db.id_cache),
            (poster_ids, "db", self.db),
            (db_package, "db", self.db),
            (resolvers, "ensure_fribb_mappings", AsyncMock()),
            (remote, "ensure_fribb_mappings", AsyncMock()),
            (resolvers, "kitsu_login_enabled", lambda: False),
            (resolvers, "fetch_anime_info_by_mal_id", AsyncMock(return_value=None)),
            (resolvers, "fetch_anime_info_by_anilist_id", AsyncMock(return_value=None)),
        ):
            patcher = patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        answers._wrong_answers.clear()
        answers._warned_at.clear()

    async def answer(self, url, params=None, **_kwargs):
        self.requests.append((url, params))
        if url == ARM_API:
            return self.reply(self.arm)
        if url == ANIZP_API:
            return self.reply({"mappings": self.anizp or {}})
        if url.startswith(MALSYNC_API) and self.malsync:
            return self.reply(self.malsync)
        if "/mappings" in url:
            return self.reply({"data": self.kitsu_mappings})
        return MagicMock(status_code=404)

    @staticmethod
    def reply(data):
        return MagicMock(status_code=200, json=MagicMock(return_value=data))

    def fribb(self, kitsu_id="100", mal_id="200", anilist_id="300", **ids):
        kitsu_id = int(kitsu_id) if kitsu_id else None
        self.db.fribb_mappings.insert_one({"kitsu_id": kitsu_id, "mal_id": mal_id, "anilist_id": anilist_id, **ids})

    def outside_requests(self):
        return len(self.requests)

    def saved(self):
        return [(d["kitsu_id"], d.get("mal_id"), d.get("anilist_id")) for d in self.db.id_cache.find()]

    def miss_length(self, source):
        miss = self.db.id_fallback_misses.find_one({"source": source})
        return miss["expires_at"] - miss["updated_at"]
