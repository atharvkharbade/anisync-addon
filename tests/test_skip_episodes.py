import tests  # noqa: F401  isort: skip

import unittest
from unittest.mock import AsyncMock, patch

import mongomock
from quart import render_template
from werkzeug.datastructures import MultiDict

from app.factory import create_app
from app.routes.meta.stremio import map_kitsu_to_stremio
from app.routes.ui.config_form import handle_configure_form
from app.services.episode_skip import SkipOptions, is_hidden, skip_options

FIELDS = ("skip_filler_episodes", "skip_mixed_episodes", "skip_recap_episodes")
AFL = {1: "filler", 2: "mixed", 3: "canon", 4: "canon"}
KITSU = {"data": {"id": "42", "attributes": {"canonicalTitle": "Example", "subtype": "tv", "episodeCount": 4}}}


class TestSkipDecisions(unittest.TestCase):
    def test_options_and_unknown_cases(self):
        filler = SkipOptions(filler=True)
        mixed = SkipOptions(mixed=True)
        recap = SkipOptions(recap=True)
        self.assertFalse(skip_options({}).any)
        for options, afl, flags, hidden in (
            (filler, "filler", None, True),
            (filler, "canon", {"filler": True}, False),
            (filler, None, {"filler": True}, True),
            (filler, None, None, None),
            (mixed, "mixed", None, True),
            (mixed, None, None, False),
            (recap, "mixed", {"recap": True}, True),
            (recap, "mixed", {"recap": False}, False),
            (recap, "mixed", {"filler": True}, None),
            (recap, "mixed", None, None),
            (SkipOptions(mixed=True, recap=True), "mixed", None, True),
            (SkipOptions(filler=True, recap=True), None, {"filler": True}, True),
        ):
            with self.subTest(options=options, afl=afl, flags=flags):
                self.assertIs(is_hidden(options, afl, flags), hidden)

    def test_movies_single_video_and_all_hidden_keep_the_original_list(self):
        for attributes, afl, ids in (
            ({"subtype": "movie", "episodeCount": 4}, AFL, ["kitsu:42"]),
            ({"subtype": "tv", "episodeCount": 1}, {1: "filler"}, ["kitsu:42:1"]),
            ({"subtype": "tv", "episodeCount": 2}, {1: "filler", 2: "filler"}, ["kitsu:42:1", "kitsu:42:2"]),
        ):
            with self.subTest(attributes=attributes), patch("app.services.db.get_jikan_episode_flags") as read:
                kitsu = {"data": {"id": "42", "attributes": {"canonicalTitle": "Example", **attributes}}}
                result = map_kitsu_to_stremio(
                    kitsu, "kitsu:42", mal_id="21", afl_types=afl, skip_options=SkipOptions(filler=True),
                )
                self.assertEqual([video["id"] for video in result["videos"]], ids)
                read.assert_not_called()


class TestSkipEpisodesRoute(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.app = create_app()
        self.user = {"uid": "skip-test"}
        self.enterContext(patch("app.routes.meta.is_valid_user_id", return_value=True))
        self.enterContext(patch("app.routes.install_access.lookup_user_key", side_effect=lambda _: (self.user, "token")))
        self.enterContext(patch("app.routes.meta.fetch_kitsu_meta", new_callable=AsyncMock, return_value=KITSU))
        self.enterContext(patch("app.routes.meta.resolve", new_callable=AsyncMock, return_value=("21", None)))
        self.enterContext(patch("app.routes.meta.fetch_anizp_metadata", new_callable=AsyncMock, return_value={}))
        self.enterContext(patch("app.routes.meta.resolve_external_ids", return_value=(None, None, None, False)))
        self.enterContext(patch("app.routes.meta.fetch_provider_overrides", new_callable=AsyncMock, return_value=(None, None)))
        self.enterContext(patch("app.services.db.get_user_anime_meta_status", return_value=None))
        self.enterContext(patch("app.routes.meta.get_show_details", new_callable=AsyncMock, return_value={}))
        self.enterContext(patch("app.services.db.get_user_watch_progress", return_value=0))
        self.afl = self.enterContext(patch("app.routes.meta.get_afl_episode_types", return_value=AFL))
        self.jikan = self.enterContext(patch(
            "app.services.db.get_jikan_episode_flags", side_effect=lambda _, ep: {"filler": False, "recap": ep == 3},
        ))
        self.fetch = self.enterContext(patch("app.routes.catalog.background_fetch_and_cache_filler", new_callable=AsyncMock))
        self.enterContext(patch("app.routes.catalog.currently_fetching_pairs", set()))
        self.client = self.app.test_client()

    async def get_meta(self):
        response = await self.client.get("/skip-token/meta/series/kitsu:42.json")
        self.assertEqual(response.status_code, 200)
        return (await response.get_json())["meta"], response.headers["Cache-Control"]

    async def test_independent_filters_keep_ids_and_only_use_needed_sources(self):
        _, cache = await self.get_meta()
        self.assertIn("max-age=86400", cache)
        self.afl.assert_not_called()
        self.jikan.assert_not_called()
        for index, field in enumerate(FIELDS, 1):
            self.user[field] = True
            self.afl.reset_mock()
            self.jikan.reset_mock()
            meta, cache = await self.get_meta()
            self.assertIn("max-age=60, stale-while-revalidate=120", cache)
            self.assertEqual([video["id"] for video in meta["videos"]], [
                f"kitsu:42:{episode}" for episode in range(1, 5) if episode != index
            ])
            self.assertEqual(self.afl.call_count, int(index != 3))
            self.assertEqual(self.jikan.call_count, 4 if index == 3 else 0)
            del self.user[field]

    async def test_cold_cache_marks_pending_then_hides_recap(self):
        self.user["skip_recap_episodes"] = True
        self.jikan.side_effect = lambda _, ep: {"filler": False, "recap": None if ep == 3 else False}
        meta, cache = await self.get_meta()
        self.assertEqual([video["episode"] for video in meta["videos"]], [1, 2, 3, 4])
        self.assertIn("max-age=60, stale-while-revalidate=120", cache)
        self.fetch.assert_awaited_once_with("21", 3)
        self.jikan.side_effect = lambda _, ep: {"filler": False, "recap": ep == 3}
        meta, _ = await self.get_meta()
        self.assertEqual([video["episode"] for video in meta["videos"]], [1, 2, 4])

    async def test_hide_filler_suppresses_header_and_keeps_mixed_label(self):
        self.user.update(show_filler_tags=True, skip_filler_episodes=True)
        with patch("app.routes.meta.build_filler_arc_header") as header:
            meta, _ = await self.get_meta()
        self.assertEqual(meta["videos"][0]["title"], "[Mixed] Episode 2")
        header.assert_not_called()
        self.jikan.assert_not_called()

    async def test_uncovered_episodes_use_jikan_for_filler(self):
        self.user["skip_filler_episodes"] = True
        self.afl.return_value = {1: "canon"}
        self.jikan.side_effect = lambda _, ep: {"filler": ep == 2, "recap": None}
        meta, _ = await self.get_meta()
        self.assertEqual([video["episode"] for video in meta["videos"]], [1, 3, 4])
        self.assertEqual([call.args[1] for call in self.jikan.call_args_list], [2, 3, 4])

    async def test_save_and_clear_switches(self):
        users = mongomock.MongoClient().test.users
        user = {"uid": "fixture", "is_guest": True, "manifest_token": "fixture", "allow_legacy_uid": False}
        users.insert_one(dict(user))
        with (
            patch("app.routes.ui.config_form.users_collection", users),
            patch("app.routes.ui.config_form.invalidate_user_watchlist_cache"),
        ):
            for value in ("true", "false"):
                await handle_configure_form(user, MultiDict({field: value for field in FIELDS}))
                saved = users.find_one({"uid": "fixture"})
                self.assertEqual([saved[field] for field in FIELDS], [value == "true"] * 3)


    async def test_warning_renders_once_immediately_after_the_hide_note(self):
        async with self.app.test_request_context("/configure"):
            html = await render_template(
                "configure/_metadata.html", user={}, catalog_title_languages=[("english", "English")],
            )
        warning = (
            '<p class="as-row-help"><strong>Stremio:</strong> turning these on or off can move watched checkmarks '
            "on shows you've already started. Set these before starting a show. Nuvio isn't affected.</p>"
        )
        self.assertEqual(html.count(warning), 1)
        self.assertNotIn("type isn't known yet", html)
        self.assertLess(html.index('id="skip_recap_episodes"'), html.index(warning))
