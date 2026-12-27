import tests  # noqa: F401  isort: skip

import asyncio
import unittest
from unittest import mock

import mongomock

from app.services import dub_service


class AniListDubLookupTest(unittest.TestCase):
    def test_string_and_int_anilist_rows_resolve_in_one_batch(self):
        fake_db = mongomock.MongoClient().db
        fake_db.id_cache.insert_many([
            {"kitsu_id": 1, "anilist_id": "100", "mal_id": "10"},
            {"kitsu_id": 2, "anilist_id": 200, "mal_id": "20"},
            {"kitsu_id": 3, "mal_id": "30"},
        ])
        metas = [{"id": "anilist:100"}, {"id": "anilist:200"}, {"id": "kitsu:3"}, {"id": "anilist:999"}]
        with mock.patch.object(dub_service, "db", fake_db), \
             mock.patch.object(dub_service, "get_dubbed_mal_ids", mock.AsyncMock(return_value={10, 20, 30})):
            kept = asyncio.run(dub_service.filter_dubbed(metas))
        self.assertEqual([m["id"] for m in kept], ["anilist:100", "anilist:200", "kitsu:3"])


if __name__ == "__main__":
    unittest.main()
