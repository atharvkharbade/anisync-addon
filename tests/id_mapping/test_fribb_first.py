"""Matches come from the local Fribb list first, gaps are filled, and a known ID is never replaced."""

import tests  # noqa: F401  isort: skip

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch

import httpx

from app.lib.id_resolver import answers, resolvers
from app.lib.id_resolver.fribb import correct_entry
from app.services.db import ids as db_ids
from tests.id_mapping.fake_services import RIGHT, Base

LOOKUPS = (
    (resolvers.resolve, "100", ("200", "300")),
    (resolvers.resolve_mal_to_kitsu, "200", "100"),
    (resolvers.resolve_anilist_to_kitsu, "300", "100"),
)


class TestOrder(Base):
    async def test_show_in_fribb_needs_no_outside_request(self):
        self.fribb()
        for lookup, asked, expected in LOOKUPS:
            with self.subTest(lookup.__name__):
                self.db.id_cache.delete_many({})
                self.assertEqual(await lookup(asked), expected)
                self.assertEqual(self.saved(), [(100, "200", "300")])
        self.assertEqual(self.outside_requests(), 0)

    async def test_show_missing_from_fribb_is_looked_up_outside(self):
        # Also what happens on a new install, before the list has loaded.
        self.arm = RIGHT
        for lookup, asked, expected in LOOKUPS:
            with self.subTest(lookup.__name__):
                self.db.id_cache.delete_many({})
                self.assertEqual(await lookup(asked), expected)
        self.assertGreater(self.outside_requests(), 0)

    async def test_list_loading_during_the_lookup_is_used(self):
        async def load(_client):
            if not self.db.fribb_mappings.count_documents({}):
                self.fribb()

        for lookup, asked, expected in LOOKUPS:
            with (
                self.subTest(lookup.__name__),
                patch.object(resolvers, "ensure_fribb_mappings", load),
                patch("app.lib.id_resolver.remote.ensure_fribb_mappings", load),
            ):
                self.db.id_cache.delete_many({})
                self.db.fribb_mappings.delete_many({})
                self.assertEqual(await lookup(asked), expected)

    async def test_new_fribb_entry_wins_over_a_saved_no_match(self):
        db_ids.record_fallback_miss("mal_chain", "200", "No Kitsu mapping")
        db_ids.record_fallback_miss("anilist_chain", "300", "No Kitsu mapping")
        self.assertIsNone(await resolvers.resolve_mal_to_kitsu("200"))
        self.fribb()
        self.assertEqual(await resolvers.resolve_mal_to_kitsu("200"), "100")
        self.db.id_cache.delete_many({})
        self.assertEqual(await resolvers.resolve_anilist_to_kitsu("300"), "100")

    async def test_id_listed_twice_uses_the_original_entry(self):
        self.fribb(kitsu_id="150", mal_id="200", anilist_id="301")
        self.fribb(kitsu_id="100", mal_id="200", anilist_id="300")
        self.assertEqual(await resolvers.resolve_mal_to_kitsu("200"), "100")
        self.db.id_cache.delete_many({})
        self.assertEqual(resolvers.bulk_resolve_to_kitsu_local(["200"], [], [])["mal:200"], "100")


    async def test_known_wrong_entry_is_corrected_until_fribb_fixes_it(self):
        def mal_id(kitsu_id, listed):
            return correct_entry({"kitsu_id": kitsu_id, "mal_id": listed, "anilist_id": "1"})["mal_id"]

        self.assertEqual(mal_id(50104, "62312"), "65066")
        self.assertEqual(mal_id(50104, "70000"), "70000")
        self.assertEqual(mal_id(100, "62312"), "62312")


class TestMissingIds(Base):
    async def test_missing_id_is_filled_from_the_next_source(self):
        for fribb, arm in (
            ({"anilist_id": None}, RIGHT),
            ({"mal_id": None}, RIGHT),
            ({"anilist_id": None}, None),
        ):
            with self.subTest(fribb=fribb, arm=arm):
                self.db.id_cache.delete_many({})
                self.db.fribb_mappings.delete_many({})
                self.fribb(**fribb)
                self.arm = arm
                self.anizp = {"kitsu_id": 100, "mal_id": 200, "anilist_id": 300}
                self.assertEqual(await resolvers.resolve("100"), ("200", "300"))
                self.assertEqual(self.saved(), [(100, "200", "300")])

    async def test_contradicting_answer_is_not_used(self):
        self.fribb(anilist_id=None)
        self.arm = {"kitsu": 100, "myanimelist": 201, "anilist": 301}
        self.anizp = {"kitsu_id": 100, "mal_id": 202, "anilist_id": 302, "imdb_id": "tt0000001"}
        self.assertEqual(await resolvers.resolve("100"), ("200", None))
        self.assertEqual(self.saved(), [(100, "200", None)])
        self.assertNotIn("imdb_id", self.db.id_cache.find_one())

    async def test_show_with_one_id_is_looked_up_outside_only_once(self):
        for fribb, expected in (({"anilist_id": None}, ("200", None)), ({"mal_id": None}, (None, "300"))):
            with self.subTest(fribb=fribb):
                self.db.id_cache.delete_many({})
                self.db.fribb_mappings.delete_many({})
                self.fribb(**fribb)
                self.requests.clear()
                self.assertEqual(await resolvers.resolve("100"), expected)
                asked = self.outside_requests()
                self.assertGreater(asked, 0)
                for _ in range(3):
                    self.assertEqual(await resolvers.resolve("100"), expected)
                self.assertEqual(self.outside_requests(), asked)

    async def test_gap_is_looked_up_again_an_hour_after_a_source_failed(self):
        self.fribb(anilist_id=None)
        self.arm = {"kitsu": 999, "myanimelist": 998, "anilist": 997}
        self.assertEqual(await resolvers.resolve("100"), ("200", None))
        self.arm = RIGHT
        self.assertEqual(await resolvers.resolve("100"), ("200", None))
        until = self.db.id_cache.find_one()["ids_checked_until"]
        self.assertLess(until, datetime.now(UTC).replace(tzinfo=None) + timedelta(hours=2))
        self.db.id_cache.update_one({}, {"$set": {"ids_checked_until": until - timedelta(hours=2)}})
        self.assertEqual(await resolvers.resolve("100"), ("200", "300"))

    async def test_source_not_knowing_a_show_is_not_a_failure(self):
        self.fribb(anilist_id=None)
        request = httpx.Request("GET", "https://example.invalid")
        error = httpx.HTTPStatusError("", request=request, response=httpx.Response(404, request=request))
        with patch.object(resolvers, "_try_anizp", AsyncMock(side_effect=error)):
            self.assertEqual(await resolvers.resolve("100"), ("200", None))
        until = self.db.id_cache.find_one()["ids_checked_until"]
        self.assertGreater(until, datetime.now(UTC).replace(tzinfo=None) + timedelta(days=6))

    async def test_saved_row_with_a_gap_is_filled_from_fribb(self):
        self.fribb()
        for mal_id, anilist_id in (("200", None), (None, "300"), (None, None)):
            with self.subTest(mal_id=mal_id, anilist_id=anilist_id):
                self.db.id_cache.delete_many({})
                self.db.id_cache.insert_one({"kitsu_id": 100, "mal_id": mal_id, "anilist_id": anilist_id})
                self.assertEqual(await resolvers.resolve("100"), ("200", "300"))
                self.assertEqual(self.saved(), [(100, "200", "300")])
        self.assertEqual(self.outside_requests(), 0)

    async def test_saved_ids_are_kept_when_fribb_differs(self):
        self.fribb(mal_id="201", anilist_id="301")
        for mal_id, anilist_id in (("200", "300"), ("200", None)):
            with self.subTest(anilist_id=anilist_id):
                self.db.id_cache.delete_many({})
                self.db.id_cache.insert_one({"kitsu_id": 100, "mal_id": mal_id, "anilist_id": anilist_id})
                self.assertEqual(await resolvers.resolve("100"), (mal_id, anilist_id))
                self.assertEqual(self.saved(), [(100, mal_id, anilist_id)])

    async def test_guess_stays_a_guess(self):
        self.fribb(mal_id="201", anilist_id="301")
        db_ids.cache_fallback_ids("100", "200", None)
        self.assertEqual(await resolvers.resolve("100"), ("200", None))
        self.assertTrue(self.db.id_cache.find_one()["is_fallback"])


class TestSplitShows(Base):
    """Kitsu has one entry where a tracker has two: the second part must not take over the first part's ID."""

    def setUp(self):
        super().setUp()
        self.fribb()
        self.arm = {"kitsu": 100, "myanimelist": 200, "anilist": 310}

    async def test_second_part_finds_the_show_without_replacing_the_first(self):
        self.assertEqual(await resolvers.resolve_anilist_to_kitsu("310"), "100")
        self.assertEqual(self.saved(), [(100, "200", "300")])
        self.assertEqual(await resolvers.resolve("100"), ("200", "300"))
        asked = self.outside_requests()
        self.assertEqual(await resolvers.resolve_anilist_to_kitsu("310"), "100")
        self.assertEqual(self.outside_requests(), asked)
        self.assertEqual(
            resolvers.bulk_resolve_to_kitsu_local(["200"], ["310", "300"], []),
            {"mal:200": "100", "anilist:310": "100", "anilist:300": "100"},
        )

    async def test_no_writer_can_replace_a_saved_id(self):
        db_ids.cache_ids("100", "200", "300")
        db_ids.cache_ids("100", "210", "310", simkl_id="400")
        self.assertEqual(self.saved(), [(100, "200", "300")])
        row = self.db.id_cache.find_one()
        self.assertEqual((row["simkl_id"], row["other_ids"]), ("400", ["mal:210", "anilist:310"]))
        self.assertEqual(db_ids.get_cached_ids_by_mal("210")["kitsu_id"], 100)

    async def test_guess_is_replaced_by_a_real_match(self):
        self.db.fribb_mappings.delete_many({})
        db_ids.cache_fallback_ids("100", "209", "309")
        db_ids.cache_ids("100", "200", "300")
        self.assertEqual(self.saved(), [(100, "200", "300")])


class TestTitleMatch(Base):
    async def check(self, **known):
        with patch.object(resolvers, "search_kitsu_by_title", AsyncMock(return_value="100")):
            return await resolvers._verified_title_fallback(
                {"titles": ["Some Show"]}, source="mal", source_id="1", **known
            )

    async def test_fribb_confirms_or_rejects_without_outside_requests(self):
        self.fribb()
        self.assertEqual(await self.check(mal_id="200"), "100")
        self.assertIsNone(await self.check(mal_id="555"))
        self.assertEqual(self.outside_requests(), 0)

    async def test_one_sided_fribb_entry_is_completed_before_comparing(self):
        self.fribb(anilist_id=None)
        self.arm = RIGHT
        self.assertEqual(await self.check(anilist_id="300"), "100")


class TestBrokenSourceWarning(Base):
    async def test_many_wrong_answers_give_one_warning(self):
        def errors(count, source="ARM"):
            with self.assertLogs("anisync.idmap", "ERROR") as logs:
                answers.logger.error("start")
                for _ in range(count):
                    with self.assertRaises(answers.WrongIdError):
                        answers.check_answered_id(source, 1, 2)
            return logs.output[1:]

        with patch.object(answers.time, "monotonic", side_effect=lambda: self.now):
            self.now = 10_000
            self.assertEqual(errors(9), [])
            broken = errors(30)
            self.assertEqual(len(broken), 1)
            self.assertIn("ARM LOOKS BROKEN", broken[0])
            self.assertEqual(errors(9, "ani.zip"), [])
            self.now += 3600
            self.assertEqual(len(errors(10)), 1)

    async def test_a_few_spread_out_wrong_answers_are_not_reported(self):
        now = [10_000]
        with patch.object(answers.time, "monotonic", side_effect=lambda: now[0]):
            with self.assertNoLogs("anisync.idmap", "ERROR"):
                for _ in range(30):
                    now[0] += 120
                    with self.assertRaises(answers.WrongIdError):
                        answers.check_answered_id("ARM", 1, 2)
