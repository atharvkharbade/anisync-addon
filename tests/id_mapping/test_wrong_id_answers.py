"""ID lookups that answer about another show than the one asked for."""

import tests  # noqa: F401  isort: skip

import unittest
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import mongomock

from app.lib.id_resolver import remote, resolvers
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
            (remote, "db", self.db),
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

    def fribb(self, kitsu_id="100", mal_id="200", anilist_id="300"):
        kitsu_id = int(kitsu_id) if kitsu_id else None
        self.db.fribb_mappings.insert_one({"kitsu_id": kitsu_id, "mal_id": mal_id, "anilist_id": anilist_id})

    def saved(self):
        return [(d["kitsu_id"], d.get("mal_id"), d.get("anilist_id")) for d in self.db.id_cache.find()]

    def miss_length(self, source):
        miss = self.db.id_fallback_misses.find_one({"source": source})
        return miss["expires_at"] - miss["updated_at"]


class TestArmAnswers(Base):
    async def test_right_answer_is_used(self):
        # ARM answers with numbers, AniSync asks with text.
        self.arm = RIGHT
        for lookup, asked, expected in (
            (resolvers.resolve, "100", ("200", "300")),
            (resolvers.resolve_mal_to_kitsu, "200", "100"),
            (resolvers.resolve_anilist_to_kitsu, "300", "100"),
        ):
            with self.subTest(lookup.__name__):
                self.db.id_cache.delete_many({})
                self.assertEqual(await lookup(asked), expected)
                self.assertEqual(self.saved(), [(100, "200", "300")])

    async def test_wrong_answer_is_skipped_for_the_next_source(self):
        self.fribb()
        missing = {"media": "TV"}
        for lookup, source, asked, expected in (
            (resolvers.resolve, "kitsu", "100", ("200", "300")),
            (resolvers.resolve_mal_to_kitsu, "myanimelist", "200", "100"),
            (resolvers.resolve_anilist_to_kitsu, "anilist", "300", "100"),
        ):
            for answer in (WRONG, {**WRONG, source: None}, missing):
                with self.subTest(lookup.__name__, answer=answer):
                    self.db.id_cache.delete_many({})
                    self.arm = answer
                    with self.assertLogs("anisync.idmap", "WARNING") as logs:
                        self.assertEqual(await lookup(asked), expected)
                    self.assertEqual(self.saved(), [(100, "200", "300")])
                    self.assertEqual(len(logs.output), 1)
                    self.assertIn("WrongIdError", logs.output[0])

    async def test_no_id_is_taken_from_a_wrong_answer(self):
        self.arm = {**WRONG, "kitsu": None}
        for lookup, asked in ((resolvers.resolve_mal_to_kitsu, "200"), (resolvers.resolve_anilist_to_kitsu, "300")):
            with self.subTest(lookup.__name__):
                self.requests.clear()
                self.assertIsNone(await lookup(asked))
                asked_kitsu = [p["filter[externalId]"] for _, p in self.requests if p and "filter[externalId]" in p]
                self.assertEqual(asked_kitsu, [asked])
        self.assertEqual(self.saved(), [])

    async def test_wrong_answer_only_leaves_a_short_miss(self):
        info = AsyncMock(return_value={"titles": ["Some Show"]})

        async def no_title_match(*_args, source, source_id, **_kwargs):
            db_ids.record_fallback_miss(source, source_id, "No candidate passed Kitsu gates")

        for answer, hours in ((WRONG, 1), (None, 24)):
            with (
                self.subTest(hours=hours),
                patch.object(resolvers, "fetch_anime_info_by_mal_id", info),
                patch.object(resolvers, "fetch_anime_info_by_anilist_id", info),
                patch.object(resolvers, "_verified_title_fallback", no_title_match),
            ):
                self.db.id_fallback_misses.delete_many({})
                self.arm = answer
                await resolvers.resolve_mal_to_kitsu("200")
                await resolvers.resolve_anilist_to_kitsu("300")
                self.assertEqual(self.miss_length("mal_chain"), timedelta(hours=hours))
                self.assertEqual(self.miss_length("anilist_chain"), timedelta(hours=hours))

    async def test_missing_half_is_not_filled_from_a_wrong_answer(self):
        for answer, mal_id, anilist_id, expected in (
            (RIGHT, None, "300", ("200", "300")),
            (RIGHT, "200", None, ("200", "300")),
            (WRONG, None, "300", (None, "300")),
            (WRONG, "200", None, ("200", None)),
            ({"myanimelist": 998}, None, "300", (None, "300")),
            (None, "200", None, ("200", None)),
        ):
            with self.subTest(answer=answer, mal_id=mal_id):
                self.arm = answer
                self.assertEqual(await resolvers._complete_mal_anilist_pair(self.client, mal_id, anilist_id), expected)

    async def test_wrong_answer_leaves_a_title_match_unproven(self):
        self.arm = WRONG
        with patch.object(resolvers, "search_kitsu_by_title", AsyncMock(return_value="100")):
            found = await resolvers._verified_title_fallback(
                {"titles": ["Some Show"]}, mal_id="200", source="mal", source_id="200"
            )
        self.assertIsNone(found)
        self.assertEqual(self.saved(), [])
        self.assertEqual(self.miss_length("mal"), timedelta(hours=1))

    async def test_every_request_asks_for_the_id_it_compares(self):
        await resolvers.resolve("100")
        await resolvers.resolve_mal_to_kitsu("200")
        await resolvers.resolve_anilist_to_kitsu("300")
        await resolvers._complete_mal_anilist_pair(self.client, "200", None)
        await resolvers._complete_mal_anilist_pair(self.client, None, "300")
        asked = [params for url, params in self.requests if url == ARM_API]
        self.assertEqual(len(asked), 5)
        for params in asked:
            self.assertIn(params["source"], params["include"].split(","))


class TestAnizpAnswers(Base):
    async def test_wrong_answer_is_skipped_for_the_next_source(self):
        self.fribb()
        self.anizp = WRONG_ANIZP
        self.assertEqual(await resolvers.resolve("100"), ("200", "300"))
        self.assertEqual(self.saved(), [(100, "200", "300")])
        self.assertNotIn("imdb_id", self.db.id_cache.find_one())
        self.db.id_cache.delete_many({})
        self.assertEqual(await resolvers.resolve_anilist_to_kitsu("300"), "100")
        self.assertEqual(self.saved(), [(100, "200", "300")])

    async def test_wrong_answer_leaves_a_title_match_unproven(self):
        self.anizp = WRONG_ANIZP
        with patch.object(resolvers, "search_kitsu_by_title", AsyncMock(return_value="100")):
            found = await resolvers._verified_title_fallback(
                {"titles": ["Some Show"]}, anilist_id="300", source="anilist", source_id="300"
            )
        self.assertIsNone(found)
        self.assertEqual(self.saved(), [])
        self.assertEqual(self.miss_length("anilist"), timedelta(hours=1))

    async def test_answer_without_the_asked_id_is_still_used(self):
        self.anizp = {"mal_id": 200, "anilist_id": 300}
        self.assertEqual(await resolvers.resolve("100"), ("200", "300"))
        self.db.id_cache.delete_many({})
        self.anizp = {"kitsu_id": 100, "mal_id": 200}
        self.assertEqual(await resolvers.resolve_anilist_to_kitsu("300"), "100")


class TestShowPageAnizp(Base):
    async def test_wrong_answer_is_not_used_or_saved(self):
        self.anizp = WRONG_ANIZP
        for asked in ({"anilist_id": "300"}, {"mal_id": "200"}):
            with self.subTest(asked), self.assertLogs("anisync.meta", "WARNING") as logs:
                self.assertEqual(await fetchers.fetch_anizp_metadata(**asked), {})
                self.assertIn("WrongIdError", logs.output[0])
        self.assertEqual(self.db.anizp_meta_cache.count_documents({}), 0)

    async def test_wrong_answer_keeps_the_saved_one(self):
        saved = {"mappings": {"anilist_id": 300}, "episodes": {"1": {"airdate": "2020-01-01"}}}
        self.db.anizp_meta_cache.insert_one({"key": "al_300", "data": saved, "expires_at": datetime(2020, 1, 1)})
        self.anizp = WRONG_ANIZP
        self.assertEqual(await fetchers.fetch_anizp_metadata(anilist_id="300"), saved)
        self.assertEqual([d["data"] for d in self.db.anizp_meta_cache.find()], [saved])

    async def test_right_or_missing_id_is_used_and_saved(self):
        for answer in ({"mal_id": 200, "anilist_id": 300}, {"mal_id": 200}):
            with self.subTest(answer=answer):
                self.db.anizp_meta_cache.delete_many({})
                self.anizp = answer
                self.assertEqual(await fetchers.fetch_anizp_metadata(anilist_id="300"), {"mappings": answer})
                self.assertEqual({d["key"] for d in self.db.anizp_meta_cache.find()}, {"al_300", "mal_200"})


class TestPosterAnizp(Base):
    async def test_wrong_answer_changes_no_ids(self):
        db_ids.cache_ids("100", "200", "300")
        db_ids.cache_ids("999", "998", "997", imdb_id="tt9999999")
        self.anizp = {**WRONG_ANIZP, "themoviedb_id": 5, "thetvdb_id": 6}
        await poster_ids.background_resolve_external_ids(kitsu_id="100", mal_id="200", anilist_id="300")
        self.assertEqual(self.saved(), [(100, "200", "300"), (999, "998", "997")])
        row, other = self.db.id_cache.find()
        self.assertFalse({"imdb_id", "tmdb_id", "tvdb_id"} & row.keys())
        self.assertEqual(other["imdb_id"], "tt9999999")

    async def test_right_or_missing_id_is_used(self):
        for asked, answer in (
            ({"anilist_id": "300"}, {"kitsu_id": 100, "anilist_id": 300, "imdb_id": "tt0000100"}),
            ({"mal_id": "200"}, {"kitsu_id": 100, "mal_id": 200, "imdb_id": "tt0000100"}),
            ({"anilist_id": "300"}, {"kitsu_id": 100, "imdb_id": "tt0000100"}),
        ):
            with self.subTest(answer=answer):
                self.db.id_cache.delete_many({})
                self.anizp = answer
                await poster_ids.background_resolve_external_ids(kitsu_id="100", **asked)
                self.assertEqual(self.db.id_cache.find_one({"kitsu_id": 100})["imdb_id"], "tt0000100")


class TestMalSync(Base):
    async def test_wrong_answer_is_skipped(self):
        self.malsync = {"id": 998, "anilistId": 997, "Sites": {"Kitsu": {"a": {"id": 999}}}}
        self.assertIsNone(await resolvers.resolve_mal_to_kitsu("200"))
        self.assertEqual(self.saved(), [])
        self.assertEqual(self.miss_length("mal_chain"), timedelta(hours=1))
        asked_kitsu = [p["filter[externalId]"] for _, p in self.requests if p and "filter[externalId]" in p]
        self.assertEqual(asked_kitsu, ["200"])

    async def test_right_or_missing_id_is_used(self):
        for answered in ({"id": 200}, {}):
            with self.subTest(answered):
                self.db.id_cache.delete_many({})
                self.malsync = {**answered, "anilistId": 300, "Sites": {"Kitsu": {"a": {"id": 100}}}}
                self.assertEqual(await resolvers.resolve_mal_to_kitsu("200"), "100")
                self.assertEqual(self.saved(), [(100, "200", "300")])


class TestSimkl(Base):
    async def lookup(self, ids):
        with patch("app.api.simkl.get_anime", AsyncMock(return_value={"ids": ids})):
            return await resolvers.resolve_simkl_to_kitsu("400")

    async def test_wrong_answer_is_skipped(self):
        self.assertIsNone(await self.lookup({"simkl": 996, "kitsu": "999", "mal": "998", "anilist": "997"}))
        self.assertEqual(self.saved(), [])

    async def test_right_or_missing_id_is_used(self):
        for answered in ({"simkl": 400}, {}):
            with self.subTest(answered):
                self.db.id_cache.delete_many({})
                self.assertEqual(await self.lookup({**answered, "kitsu": "100", "mal": "200"}), "100")
                self.assertEqual(self.db.id_cache.find_one()["simkl_id"], "400")


class TestTitleLookups(unittest.IsolatedAsyncioTestCase):
    async def look_up(self, fetch, asked, anilist, mal=None):
        reply = MagicMock(status_code=200 if mal else 404, json=MagicMock(return_value=mal))
        self.gql = AsyncMock(return_value={"data": {"Media": anilist}})
        with (
            patch("app.api.anilist._gql", self.gql),
            patch("config.Config.MAL_CLIENT_ID", "client"),
            patch.object(remote, "get_client", return_value=MagicMock(get=AsyncMock(return_value=reply))),
        ):
            return await fetch(asked)

    async def test_anilist_answer_about_another_show_is_not_used(self):
        wrong = {"id": 997, "idMal": 998, "title": {"english": "Other Show"}}
        for fetch, asked in ((remote.fetch_anime_info_by_mal_id, "200"), (remote.fetch_anime_info_by_anilist_id, "300")):
            with self.subTest(fetch.__name__), self.assertLogs("anisync.idmap", "WARNING") as logs:
                self.assertIsNone(await self.look_up(fetch, asked, wrong))
                self.assertIn("WrongIdError", logs.output[0])

    async def test_mal_is_asked_after_a_wrong_anilist_answer(self):
        wrong = {"id": 997, "idMal": 998, "title": {"english": "Other Show"}}
        info = await self.look_up(
            remote.fetch_anime_info_by_mal_id, "200", wrong, {"id": 200, "title": "Some Show"}
        )
        self.assertEqual((info["mal_id"], info["anilist_id"], info["titles"]), ("200", None, ["Some Show"]))

    async def test_mal_answer_is_checked_too(self):
        for answered, titles in ((998, None), (200, ["Some Show"]), (None, ["Some Show"])):
            with self.subTest(answered=answered):
                info = await self.look_up(
                    remote.fetch_anime_info_by_mal_id, "200", None, {"id": answered, "title": "Some Show"}
                )
                self.assertEqual(info and info["titles"], titles)

    async def test_right_answer_is_used_and_names_the_asked_id(self):
        right = {"id": 300, "idMal": 200, "title": {"english": "Some Show"}}
        for fetch, asked, field in (
            (remote.fetch_anime_info_by_mal_id, "200", "idMal"), (remote.fetch_anime_info_by_anilist_id, "300", "id"),
        ):
            with self.subTest(fetch.__name__):
                info = await self.look_up(fetch, asked, right)
                self.assertEqual((info["mal_id"], info["anilist_id"], info["titles"]), ("200", "300", ["Some Show"]))
                self.assertIn(field, self.gql.await_args.args[1].split("{", 2)[2].split())
