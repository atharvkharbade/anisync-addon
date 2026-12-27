import tests  # noqa: F401  isort: skip

import unittest
from unittest.mock import AsyncMock, Mock, patch

import mongomock

from app.factory import create_app
from app.routes.catalog.discovery.handler import handle_discovery_catalog
from app.routes.catalog.search import handle_search_catalog
from app.routes.catalog.sorting import apply_content_filters
from app.routes.catalog.sorting.content_filters import excluded_by_user


class TestCatalogContentFilters(unittest.IsolatedAsyncioTestCase):
    async def test_series_release_filter_and_seasonal_exception(self):
        items = [
            {"status": status} for status in ("NOT_YET_RELEASED", "Upcoming", "unreleased", "TBA", "Not yet aired")
        ] + [
            {"start_date": "2999-01-01"},
            {"status": "RELEASING", "start_date": "2999-01-01"},
            {"status": "current"}, {"status": "HIATUS"}, {"status": "FINISHED"}, {"status": "CANCELLED"},
            {"start_date": "2999-01"}, {"start_date": "2999"}, {}, {"type": "movie", "status": "upcoming"},
        ]
        for context, suffix in (("catalog", "catalogs"), ("search", "search")):
            user = {f"hide_unreleased_series_{suffix}": True}
            self.assertEqual(await apply_content_filters(items, user, "row", context=context), items[6:])
            self.assertIs(await apply_content_filters(items, {}, "row", context=context), items)
        for genre in ("Upcoming", "Next Season"):
            self.assertIs(await apply_content_filters(
                items, {"hide_unreleased_series_catalogs": True}, "anisync_seasonal", context="catalog", genre=genre,
            ), items)
            movies = [{"type": "movie", "status": "NOT_YET_RELEASED"}]
            self.assertIs(await apply_content_filters(
                movies, {"hide_unreleased_movies_catalogs": True}, "anisync_seasonal", context="catalog", genre=genre,
            ), movies)

    async def test_discover_filters_before_slice(self):
        app = create_app()
        db = mongomock.MongoClient().test
        metas = [{"id": f"kitsu:{i}", "status": "upcoming" if i < 4 else "current"} for i in range(1, 11)]
        db.discovery_catalogs_cache.insert_one({"catalog_id": "anisync_trending", "metas": metas})
        async with app.test_request_context("/?limit=3"):
            with (
                patch("app.routes.catalog.discovery.handler.db", db),
                patch("app.routes.catalog.discovery.handler.format_catalog_metas_async", side_effect=lambda items, *_: items),
            ):
                response = await handle_discovery_catalog(
                    {"hide_unreleased_series_catalogs": True, "hide_nsfw": False},
                    "u", "series", "anisync_trending", {"skip": "1"},
                )
        self.assertEqual([m["id"] for m in (await response.get_json())["metas"]], ["kitsu:5", "kitsu:6", "kitsu:7"])

    async def test_search_filters_one_upstream_page_and_reads_it_from_cache(self):
        app = create_app()
        db = mongomock.MongoClient().test
        items = [{"id": str(i), "attributes": {"status": "upcoming" if i < 5 else "finished"}} for i in range(1, 6)]
        client = Mock(get=AsyncMock(return_value=Mock(status_code=200, json=Mock(return_value={"data": items}))))
        with (
            patch("app.services.db.db", db),
            patch("app.routes.catalog.search.kitsu_login_enabled", return_value=False),
            patch("app.routes.catalog.search.get_client", return_value=client),
            patch("app.routes.catalog.search.format_catalog_metas_async", side_effect=lambda metas, *_: metas),
        ):
            async with app.test_request_context("/"):
                for _ in range(2):
                    response = await handle_search_catalog(
                        {"hide_unreleased_series_search": True}, "u", "series", "anisync_search", {"search": "anime"},
                    )
                    self.assertEqual([m["id"] for m in (await response.get_json())["metas"]], ["kitsu:5"])
        self.assertEqual(client.get.await_count, 1)
        self.assertEqual(db.kitsu_search_cache.find_one()["metas"][0]["id"], "kitsu:1")

    async def test_watchlists_do_not_apply_content_filter(self):
        from app.routes.catalog.watchlist import anilist, kitsu, mal, simkl
        from app.routes.catalog.watchlist.combined import handler

        app = create_app()
        user = {"hide_unreleased_series_catalogs": True}
        with patch("app.routes.catalog.sorting.content_filters.apply_content_filters", new_callable=AsyncMock) as unwanted:
            async with app.test_request_context("/"):
                await anilist.handle_anilist_catalog(user, "u", "anime", "anilist_watching", {})
                await kitsu.handle_kitsu_catalog(user, "u", "anime", "kitsu_watching", {})
                await mal.handle_mal_catalog(user, "u", "anime", "mal_watching", {})
                await simkl.handle_simkl_catalog(user, "u", "anime", "simkl_watching", {})
                await handler.handle_combined_catalog(user, "u", "anime", "comb_watching", {})
            unwanted.assert_not_called()

    async def test_exclusions_match_known_values_and_whole_words_even_in_seasonal(self):
        items = [
            {"name": "War Story", "status": "upcoming"},
            {"name": "Warrior"},
            {"title_obj": {"titles": {"en": "A WAR STORY"}}},
            {"description": "The war was long."},
            {"genres": ["Action"]},
            {"tags": ["Aliens"]},
            {},
        ]
        user = {
            "excluded_genres": ["Action"], "excluded_tags": ["Aliens"], "excluded_keywords": ["war"],
            "hide_unreleased_series_catalogs": True,
        }
        self.assertEqual(await apply_content_filters(
            items, user, "anisync_seasonal", context="catalog", genre="Upcoming",
        ), [items[1], items[-1]])
        self.assertEqual(await apply_content_filters(items, user, "anisync_search", context="search"), [items[1], items[-1]])

    async def test_save_and_clear_exclusions(self):
        from werkzeug.datastructures import MultiDict

        from app.routes.ui.config_form import handle_configure_form

        users = mongomock.MongoClient().test.users
        user = {"uid": "fixture", "manifest_token": "fixture-token", "allow_legacy_uid": False, "is_guest": True}
        users.insert_one(dict(user))
        markers = {f"excluded_{key}__present": "1" for key in ("genres", "tags", "keywords")}
        words = [f"word{i}" for i in range(35)]
        form = MultiDict({
            **markers,
            "excluded_genres": ["Action", "unknown", "Comedy", "Action"],
            "excluded_tags": ["Aliens", "made up", "Time Manipulation"],
            "excluded_keywords": ",".join([" War ", "war", "a", "x" * 41, *words]),
        })
        with (
            patch("app.routes.ui.config_form.users_collection", users),
            patch("app.routes.ui.config_form.invalidate_user_watchlist_cache"),
        ):
            await handle_configure_form(user, form)
            self.assertEqual(user["excluded_genres"], ["Action", "Comedy"])
            self.assertEqual(user["excluded_tags"], ["Aliens", "Time Manipulation"])
            self.assertEqual(user["excluded_keywords"], ["War", *words[:29]])
            await handle_configure_form(user, MultiDict(markers))
            self.assertEqual([user[field] for field in ("excluded_genres", "excluded_tags", "excluded_keywords")], [[], [], []])


class TestExcludedKeywords(unittest.TestCase):
    def test_punctuation_keywords_and_word_boundaries(self):
        user_18 = {"excluded_keywords": ["18+"]}
        for title in ("18+Anime", "18+ ", "Show 18+ Movie", "Show 18+"):
            with self.subTest(title=title):
                self.assertTrue(excluded_by_user({"name": title}, user_18))

        user_re_colon = {"excluded_keywords": ["Re:"]}
        for title in ("Re:Zero", "The Re:Zero", "Zero Re:"):
            with self.subTest(title=title):
                self.assertTrue(excluded_by_user({"name": title}, user_re_colon))

        self.assertFalse(excluded_by_user({"name": "Return"}, {"excluded_keywords": ["Re"]}))
        self.assertFalse(excluded_by_user({"name": "party"}, {"excluded_keywords": ["art"]}))


class TestKitsuTags(unittest.IsolatedAsyncioTestCase):

    async def test_kitsu_rows_with_tags_only_are_kept_unless_tag_excluded(self):
        kids_kitsu = {
            "id": "kitsu:51045",
            "kitsu_id": "51045",
            "anilist_id": None,
            "mal_id": None,
            "genres": [],
            "tags": ["Kids"],
        }
        empty_kitsu = {
            "id": "kitsu:99999",
            "kitsu_id": "99999",
            "anilist_id": None,
            "mal_id": None,
            "genres": [],
            "tags": [],
        }

        kept = await apply_content_filters(
            [kids_kitsu, empty_kitsu],
            {"excluded_genres": ["Comedy"]},
            "anisync_trending",
            context="catalog",
        )
        self.assertEqual(kept, [kids_kitsu])

        dropped_by_tag = await apply_content_filters(
            [kids_kitsu],
            {"excluded_tags": ["Kids"]},
            "anisync_trending",
            context="catalog",
        )
        self.assertEqual(dropped_by_tag, [])
