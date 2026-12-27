import tests  # noqa: F401  isort: skip

import types
import unittest
from contextlib import nullcontext
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from pymongo.errors import PyMongoError
from quart import Quart

import run
from app.api import anilist
from app.lib.catalog_posters import recommendation_editor_rows
from app.lib.starter_lineups import build_starter_lineups
from app.routes.catalog import catalog_bp, recommendations
from app.routes.catalog import recommendations as rec_route
from app.routes.manifest import builder, catalogs
from app.routes.ui import config_form
from app.services.db import account_cleanup, playback_grants
from app.services.recommendations import ai_enhancer, cache, pipeline, shared_cache, themes
from app.services.recommendations.history import HistoryShows
from app.services.recommendations.pipeline import orchestrator, theme_rows
from tests.support.config_page import isolated_configure_save

IDS = themes.THEME_IDS
USER = {"uid": "fixture-user", "enable_recommendations": True, "rec_theme_rows": 3, "catalogs": list(IDS)}
NO_WATCHED = (set(), set(), set(), set())
PROFILE = {
    ("genre", "Fantasy"): 0.6,
    ("genre", "Drama"): 0.5,
    ("genre", "Action"): 0.2,
    ("tag", "Magic"): 0.6,
    ("tag", "Found Family"): 0.5,
    ("tag", "Time Loop"): 0.3,
    ("tag", "Detective"): 0.1,
}


def media(aid, **overrides):
    return {
        "id": aid,
        "idMal": aid + 1000,
        "genres": ["Fantasy"],
        "tags": [{"name": "Magic", "rank": 60}],
        "title": {"english": f"Anime {aid}"},
        "format": "TV",
        "seasonYear": 2020,
        "averageScore": 80,
        "popularity": 10000,
        "isAdult": False,
        **overrides,
    }


def item(aid, **overrides):
    return {
        "id": f"anilist:{aid}",
        "anilist_id": str(aid),
        "name": f"Anime {aid}",
        "year": 2020,
        "genres": ["Fantasy"],
        "adult_known": True,
        **overrides,
    }


def pin(*items, **overrides):
    return {
        "kind": "core",
        "genre": "Fantasy",
        "tag": "Magic",
        "title": "Magical Fantasy",
        "source": "auto",
        "assigned_at": datetime(2025, 1, 1, tzinfo=UTC),
        "items": list(items),
        **overrides,
    }


def prepared():
    return SimpleNamespace(
        profile=PROFILE,
        features={},
        top_rows=[],
        discovered=[],
        favorite_rows=[],
        assigned_rows=[],
        slot_candidates=[],
        fallbacks=[],
    )


class ThemeDesignTests(unittest.IsolatedAsyncioTestCase):
    async def test_auto_rows_are_deterministic_and_use_distinct_positive_facets(self):
        async def fill(row, *_):
            base = ("core", "blend", "discovery").index(row["kind"]) * 100
            return [item(base + index) for index in range(1, 9)]

        with (
            patch.object(theme_rows, "_fill_theme", side_effect=fill),
            patch.object(theme_rows, "request_theme_design") as ai,
        ):
            first = await theme_rows.refresh_theme_rows(USER, {}, {}, NO_WATCHED, prepared(), [])
            second = await theme_rows.refresh_theme_rows(USER, {}, {}, NO_WATCHED, prepared(), [])
        self.assertEqual(
            [(row["genre"], row["tag"]) for row in first.values()],
            [("Fantasy", "Magic"), ("Drama", "Found Family"), ("Action", "Time Loop")],
        )
        for key in IDS:
            self.assertEqual({**first[key], "assigned_at": None}, {**second[key], "assigned_at": None})
        ai.assert_not_called()

    async def test_ai_only_sees_tracker_backed_features_and_invalid_kind_can_fall_back(self):
        history = {
            "tracker": {"title": "Tracker Series", "status": "completed", "rating": 8, "anilist_id": "1"},
            "playback": {
                "title": "Private Viewing",
                "status": "completed",
                "rating": 10,
                "anilist_id": "2",
                "playback_only": True,
            },
        }
        source = prepared()
        source.features = {1: media(1), 2: media(2, tags=[{"name": "Vampire", "rank": 100}])}
        reply = {
            "themes": [
                {"kind": "core", "title": "Tracker Series Marathon", "genre": " fantasy ", "tag": "magic"},
                {"kind": "blend", "title": "Made Up", "genre": "Drama", "tag": "Nonexistent Tag"},
                {"kind": "discovery", "title": ["Wrong type"], "genre": "Action", "tag": "Time Loop"},
            ]
        }

        async def fill(row, *_):
            base = ("core", "blend", "discovery").index(row["kind"]) * 100
            return [item(base + index) for index in range(1, 9)]

        with (
            patch.object(theme_rows, "request_theme_design", return_value=reply) as ai,
            patch.object(theme_rows, "_fill_theme", side_effect=fill),
        ):
            rows = await theme_rows.refresh_theme_rows(
                {**USER, "gemini_api_key": "test"},
                {},
                history,
                NO_WATCHED,
                source,
                [],
            )
        ai.assert_awaited_once()
        prompt = ai.call_args.args[1]
        self.assertIn("Tracker Series", prompt)
        self.assertNotIn("Private Viewing", prompt)
        self.assertNotIn('"Vampire":', prompt)
        self.assertEqual((rows[IDS[0]]["title"], rows[IDS[0]]["source"]), ("Magical Fantasy", "ai"))
        self.assertEqual([rows[key]["source"] for key in IDS[1:]], ["auto", "auto"])

    def test_duplicate_kind_pair_and_invalid_title_characters(self):
        core = {"kind": "core", "title": "“Magic” ✨", "genre": "Fantasy", "tag": "Magic"}
        self.assertEqual(
            theme_rows._validate_ai({"themes": [core]}, theme_rows.THEME_GENRES, [])["core"]["title"],
            "Magical Fantasy",
        )
        self.assertEqual(theme_rows._validate_ai({"themes": [core, core]}, theme_rows.THEME_GENRES, []), {})
        self.assertNotIn(
            "blend",
            theme_rows._validate_ai({"themes": [core, {**core, "kind": "blend"}]}, theme_rows.THEME_GENRES, []),
        )

    async def test_provider_malformed_payload_or_http_error_consumes_one_attempt(self):
        for user, response in (
            ({"gemini_api_key": "key"}, Mock(status_code=503)),
            (
                {"ai_provider": "deepseek", "deepseek_api_key": "key"},
                Mock(
                    status_code=200,
                    json=Mock(return_value={"choices": [{"message": {"content": "invalid JSON"}}]}),
                ),
            ),
        ):
            with self.subTest(user=user), patch.object(ai_enhancer, "get_client") as client:
                client.return_value.post = AsyncMock(return_value=response)
                self.assertIsNone(await ai_enhancer.request_theme_design(user, "theme prompt"))
                # A busy Gemini model (503) falls through the model list; DeepSeek has one model.
                expected = len(ai_enhancer.GEMINI_MODELS) if "gemini_api_key" in user else 1
                self.assertEqual(client.return_value.post.await_count, expected)
        with patch.object(ai_enhancer, "get_client") as client:
            self.assertIsNone(
                await ai_enhancer.request_theme_design(
                    {"gemini_api_key": "key", "enable_ai_recommendations": False},
                    "theme prompt",
                )
            )
        client.assert_not_called()


class ThemeFillTests(unittest.IsolatedAsyncioTestCase):
    async def test_theme_filter_and_dedup_use_rank_spoilers_eligibility_and_aliases(self):
        related = {"edges": [{"relationType": "SEQUEL", "node": {"type": "ANIME", "id": 9}}]}
        page = [
            media(1),
            media(2),
            media(3, isAdult=True),
            media(4, genres=["Fantasy", "Horror"], format="MOVIE"),
            media(5, tags=[{"name": "Magic", "rank": 59}]),
            media(6, tags=[{"name": "Magic", "rank": 90, "isMediaSpoiler": True}]),
            media(7, genres=["Romance"]),
            media(8, relations=related),
            media(9),
            media(10),
            media(11),
        ]
        user = {**USER, "rec_excluded_movie_genres": ["Horror"]}
        watched = ({"1001"}, set(), {"kitsu-watched"}, set())
        with (
            patch.object(theme_rows, "get_discovery_page", return_value=(page, False)) as query,
            patch.object(theme_rows, "bulk_resolve_to_kitsu", return_value={"anilist:2": "kitsu-watched"}) as resolve,
        ):
            selected = await theme_rows._fill_theme(
                pin(),
                user,
                watched,
                prepared(),
                {("mal_id", "1010")},
                {("anilist_id", "8")},
            )
            unfiltered = await theme_rows._fill_theme(
                pin(),
                {**user, "recommendations_filter_watched": False},
                watched,
                prepared(),
                set(),
                set(),
            )
        self.assertEqual([entry["anilist_id"] for entry in selected], ["9", "11"])
        self.assertTrue({"1", "2"} <= {entry["anilist_id"] for entry in unfiltered})
        resolve.assert_awaited()
        self.assertTrue(resolve.call_args.kwargs["skip_external"])
        key, graphql, variables, page_path, items_key, page_number = query.call_args.args
        self.assertTrue(key.startswith("theme:v2:"))
        self.assertEqual((page_path, items_key, page_number), (("Page",), "media", 1))
        self.assertIn("pageInfo { hasNextPage }", graphql)
        self.assertIn("minimumTagRank: $rank", graphql)
        self.assertEqual(
            variables,
            {
                "genre": "Fantasy",
                "tag": "Magic",
                "rank": 60,
                "adult": False,
                "sort": ["SCORE_DESC", "POPULARITY_DESC"],
            },
        )

    async def test_follow_ups_and_listed_franchises_are_skipped(self):
        def edge(kind, target):
            return {"edges": [{"relationType": kind, "node": {"type": "ANIME", "id": target}}]}

        page = [
            media(21, relations=edge("SEQUEL", 22)),  # a first season stays
            media(22, relations=edge("PREQUEL", 21)),  # its second season does not
            media(23, format="MOVIE", relations=edge("PARENT", 99)),  # a side movie does not
            media(24, relations=edge("SEQUEL", 25)),  # first season of a listed franchise
            media(26),
        ]
        with (
            patch.object(theme_rows, "get_discovery_page", return_value=(page, False)),
            patch.object(theme_rows, "bulk_resolve_to_kitsu", return_value={}),
        ):
            listed = await theme_rows._fill_theme(pin(), USER, NO_WATCHED, prepared(), set(), set(), {25})
            open_lists = await theme_rows._fill_theme(pin(), USER, NO_WATCHED, prepared(), set(), set())
        self.assertEqual(sorted(entry["anilist_id"] for entry in listed), ["21", "26"])
        self.assertEqual(sorted(entry["anilist_id"] for entry in open_lists), ["21", "24", "26"])

    async def test_heavy_watcher_reads_more_pages_until_the_row_is_full(self):
        # Page 1 is all watched, as it is for someone with a long list; later pages fill the row.
        seen_page = [media(i) for i in range(1, 51)]
        fresh_page = [media(i) for i in range(101, 121)]
        more_page = [media(i) for i in range(201, 221)]
        watched = (set(), {str(i) for i in range(1, 51)}, set(), set())
        pages = {1: (seen_page, True), 2: (fresh_page, True), 3: (more_page, True), 4: ([media(999)], False)}
        with (
            patch.object(theme_rows, "get_discovery_page", side_effect=lambda *a: pages[a[5]]) as query,
            patch.object(theme_rows, "bulk_resolve_to_kitsu", return_value={}),
        ):
            selected = await theme_rows._fill_theme(pin(), USER, watched, prepared(), set(), set())
        self.assertEqual([call.args[5] for call in query.call_args_list], [1, 2, 3])
        self.assertEqual(len(selected), theme_rows.THEME_ROW_SIZE)
        self.assertFalse({entry["anilist_id"] for entry in selected} & watched[1])

    async def test_adult_content_allowed_leaves_is_adult_out_of_the_query(self):
        # AniList treats an explicit null isAdult as "matches nothing", which emptied every theme row.
        with (
            patch.object(theme_rows, "get_discovery_page", return_value=([media(1)], False)) as query,
            patch.object(theme_rows, "bulk_resolve_to_kitsu", return_value={}),
        ):
            await theme_rows._fill_theme(pin(), {**USER, "hide_nsfw": False}, NO_WATCHED, prepared(), set(), set())
            await theme_rows._fill_theme(pin(), USER, NO_WATCHED, prepared(), set(), set())
        allowed, hidden = query.call_args_list[0].args[2], query.call_args_list[-1].args[2]
        self.assertNotIn("adult", allowed)
        self.assertIs(hidden["adult"], False)

        from app.services.recommendations.pipeline import top_picks

        with patch.object(top_picks, "collect_discovery", AsyncMock(return_value=[])) as collect:
            await top_picks.discover_top_picks({("genre", "Drama"): 1.0}, datetime(2026, 12, 1, tzinfo=UTC), hide_nsfw=False)
        self.assertTrue(collect.await_args_list)
        self.assertFalse(any("adult" in call.args[2] for call in collect.await_args_list))

    async def test_paging_stops_when_anilist_runs_out_or_fails_after_a_page(self):
        watched = (set(), {"1"}, set(), set())
        with (
            patch.object(theme_rows, "get_discovery_page", return_value=([media(1), media(2)], False)) as query,
            patch.object(theme_rows, "bulk_resolve_to_kitsu", return_value={}),
        ):
            selected = await theme_rows._fill_theme(pin(), USER, watched, prepared(), set(), set())
        self.assertEqual(query.await_count, 1)
        self.assertEqual([entry["anilist_id"] for entry in selected], ["2"])

        failure = anilist.AnilistRecommendationDeferred("budget")
        with (
            patch.object(theme_rows, "get_discovery_page", side_effect=[([media(2)], True), failure]),
            patch.object(theme_rows, "bulk_resolve_to_kitsu", return_value={}),
        ):
            partial = await theme_rows._fill_theme(pin(), USER, watched, prepared(), set(), set())
        self.assertEqual([entry["anilist_id"] for entry in partial], ["2"])

    def test_auto_title_does_not_repeat_the_genre(self):
        self.assertEqual(theme_rows._title("Fantasy", "Urban Fantasy"), "Urban Fantasy")
        self.assertEqual(theme_rows._title("Action", "Magic"), "Magical Action")

    async def test_short_first_choice_tries_auto_once_and_budget_caps_at_six(self):
        with patch.object(theme_rows, "_fill_theme", side_effect=[[]] * 6) as queries:
            rows = await theme_rows.refresh_theme_rows(USER, {}, {}, NO_WATCHED, prepared(), [])
        self.assertEqual(rows, {})
        self.assertEqual(queries.await_count, 6)

        with patch.object(theme_rows, "_fill_theme", side_effect=[[], [item(i) for i in range(8)]]) as queries:
            rows = await theme_rows.refresh_theme_rows(
                {**USER, "rec_theme_rows": 1},
                {},
                {},
                NO_WATCHED,
                prepared(),
                [],
            )
        self.assertEqual(queries.await_count, 2)
        self.assertNotEqual(queries.call_args_list[0].args[0]["tag"], rows[IDS[0]]["tag"])

    async def test_minimum_counts_eligible_items_and_refresh_keeps_titles(self):
        both_tags = [{"name": "Magic", "rank": 90}, {"name": "Found Family", "rank": 90}]
        overlap = media(1, genres=["Fantasy", "Drama"], tags=both_tags)
        fantasy = [overlap, *(media(i) for i in range(2, 9))]
        drama = [
            overlap,
            *(media(i, genres=["Drama"], tags=both_tags) for i in range(9, 16)),
        ]
        user = {**USER, "rec_theme_rows": 2}
        with (
            patch.object(
                theme_rows, "get_discovery_page",
                side_effect=[(fantasy, False), (drama, False), ([], False), (fantasy[:1], False)],
            ) as query,
            patch.object(theme_rows, "bulk_resolve_to_kitsu", return_value={}),
        ):
            assigned = await theme_rows.refresh_theme_rows(user, {}, {}, NO_WATCHED, prepared(), [])
            self.assertEqual(tuple(assigned), IDS[:1])
            self.assertEqual(len(assigned[IDS[0]]["items"]), theme_rows.MIN_THEME_ITEMS)
            refreshed = await theme_rows.refresh_theme_rows(
                {**user, "rec_theme_rows": 1},
                assigned,
                {},
                NO_WATCHED,
                SimpleNamespace(profile={}, features={}),
                [],
            )
        self.assertEqual(query.await_count, 4)
        self.assertEqual(refreshed[IDS[0]], {**assigned[IDS[0]], "items": [assigned[IDS[0]]["items"][0]]})

    async def test_shared_hit_bypasses_exhausted_budget_and_empty_is_valid(self):
        budget = shared_cache.AniListBudget()
        budget.attempts = budget.limit
        token = anilist.recommendation_attempt_budget.set(budget)
        try:
            with patch.object(shared_cache, "discovery") as discovery, patch.object(anilist, "get_client") as client:
                discovery.find_one.return_value = {"items": []}
                rows = await theme_rows.refresh_theme_rows(USER, {IDS[0]: pin(item(1))}, {}, NO_WATCHED, prepared(), [])
                self.assertEqual(rows[IDS[0]]["items"], [])
                client.return_value.post.assert_not_called()
                discovery.find_one.return_value = None
                old = {IDS[0]: pin(item(1), item(2, is_adult=True))}
                rows = await theme_rows.refresh_theme_rows(USER, old, {}, NO_WATCHED, prepared(), [])
                self.assertEqual(rows[IDS[0]]["items"], [item(1)])
                client.return_value.post.assert_not_called()
        finally:
            anilist.recommendation_attempt_budget.reset(token)

    async def test_partial_graphql_or_history_refilters_old_items_and_preserves_pin(self):
        old = {IDS[0]: pin(item(1), item(2), item(3, is_adult=True))}
        watch = (set(), {"2"}, set(), set())
        with (
            patch.object(shared_cache, "discovery") as discovery,
            patch.object(anilist, "_gql", return_value={"data": {"Page": {"media": []}}, "errors": [{}]}) as query,
        ):
            discovery.find_one.return_value = None
            user = {**USER, "rec_theme_rows": 1}
            rows = await theme_rows.refresh_theme_rows(user, old, {}, watch, prepared(), [])
            self.assertEqual(rows[IDS[0]], {**old[IDS[0]], "items": [item(1)]})
            query.assert_awaited_once()
            history = HistoryShows()
            history.complete = False
            rows = await theme_rows.refresh_theme_rows(USER, old, history, watch, prepared(), [])
            self.assertEqual(rows, {IDS[0]: {**old[IDS[0]], "items": [item(1)]}})
            query.assert_awaited_once()

    async def test_theme_error_keeps_published_core_result(self):
        hooks = []
        with (
            patch.object(pipeline, "get_user", return_value=USER),
            patch.object(pipeline, "get_popular_fallbacks", return_value=[]),
            patch.object(orchestrator, "recommendations_cache_collection"),
            patch.object(orchestrator, "recommendation_signature", return_value="settings"),
            patch.object(orchestrator, "fetch_user_watchlist_history", return_value=({}, *NO_WATCHED)),
            patch.object(orchestrator, "prepare_seed_recommendations", return_value=prepared()),
            patch.object(orchestrator, "read_theme_map", return_value={}),
            patch.object(
                orchestrator, "publish_slot_snapshot", side_effect=lambda *_: hooks.append("core") or {"slot_map": {}}
            ),
            patch.object(orchestrator, "refresh_theme_rows", side_effect=anilist.AnilistRecommendationDeferred()),
        ):
            counts = await orchestrator._update_recommendations_cache_impl(
                "fixture-user", force=True, lease_owner="owner"
            )
        self.assertEqual(hooks, ["core"])
        self.assertEqual(counts, {"anisync_rec": 0, "anisync_loved": 0})


class ThemeLifecycleTests(unittest.IsolatedAsyncioTestCase):
    def test_publish_is_fenced_across_settings_and_disconnect_and_does_not_use_ttl(self):
        old = {IDS[0]: pin(item(1))}
        new = {IDS[0]: {**old[IDS[0]], "items": [item(2)]}}
        with (
            patch.object(themes, "account_lock", side_effect=lambda _: nullcontext()),
            patch.object(themes, "exact_user", return_value=USER),
            patch.object(themes, "transfer_in_progress", return_value=False),
            patch.object(cache, "recommendation_signature", return_value="settings") as signature,
            patch.object(cache, "recommendations_cache_collection") as lease,
            patch.object(themes, "theme_collection") as collection,
        ):
            collection.find_one.return_value = {"rows": old}
            lease.find_one.return_value = {"_id": "lease"}
            self.assertTrue(themes.publish_theme_map("fixture-user", "worker", "settings", old, new))
            collection.update_one.assert_called_once_with({"_id": "fixture-user"}, {"$set": {"rows": new}}, upsert=True)
            self.assertIn("lease_until", lease.find_one.call_args.args[0])
            lease.find_one.return_value = None
            self.assertFalse(themes.publish_theme_map("fixture-user", "worker", "settings", old, new))
            lease.find_one.return_value = {"_id": "new lease"}
            signature.return_value = "changed-count"
            self.assertFalse(themes.publish_theme_map("fixture-user", "worker", "settings", old, new))
            signature.return_value = "settings"
            collection.find_one.return_value = {"rows": {}}
            self.assertFalse(themes.publish_theme_map("fixture-user", "worker", "settings", old, new))
            collection.update_one.assert_called_once()

    def test_disconnect_clears_items_and_account_cleanup_deletes_pins(self):
        database = Mock()
        collections = {}
        database.get_collection.side_effect = lambda key: collections.setdefault(key, Mock())
        with patch.object(playback_grants, "db", database):
            playback_grants._invalidate_history("fixture-user", "stremio", None, discard=True)
        collection = collections[themes.THEME_COLLECTION]
        self.assertEqual(
            set(collection.update_one.call_args.args[1]["$unset"]),
            {f"rows.{key}.items" for key in IDS},
        )
        collection.delete_one.assert_not_called()
        with patch.object(account_cleanup, "clear_accounts"):
            account_cleanup.clear_deleted_account(database, "fixture-user", [])
        collection.delete_one.assert_called_once_with({"_id": "fixture-user"})

    def test_manifest_and_editor_respect_live_row_names(self):
        user = {**USER, "catalog_configs": {IDS[0]: {"title": "Old override", "shape": "landscape"}}}
        old = {IDS[0]: pin(item(1)), IDS[1]: pin(title="Unfilled Theme")}
        with (
            patch.object(builder, "filter_user_catalogs", wraps=catalogs.filter_user_catalogs),
            patch.object(catalogs, "read_theme_map", side_effect=[{}, old, old]),
            patch.object(catalogs, "read_or_assign_slots", return_value={}),
            patch.object(catalogs, "live_row_names", return_value=True),
            patch.object(catalogs, "get_kitsu_grant", return_value=None),
        ):
            renders = [
                builder.build_user_manifest("fixture-user", user, schedule_recommendations=False) for _ in range(3)
            ]
        self.assertFalse([row for row in renders[0]["catalogs"] if row["id"] in IDS])
        self.assertEqual(renders[1], renders[2])
        theme = [row for row in renders[1]["catalogs"] if row["id"] in IDS]
        self.assertEqual(
            [(row["id"], row["name"], row["posterShape"]) for row in theme],
            [
                (IDS[0], "Magical Fantasy", "landscape"),
            ],
        )
        with (
            patch("app.services.recommendations.slots.live_row_names", return_value=True),
            patch.object(themes, "read_theme_map", return_value=old),
        ):
            _, editor = recommendation_editor_rows(user, include_inactive_themes=True)
        self.assertIn((IDS[0], "Magical Fantasy", "rec"), editor)

        with (
            patch.object(builder, "filter_user_catalogs", wraps=catalogs.filter_user_catalogs),
            patch.object(catalogs, "read_theme_map", return_value={}),
            patch.object(catalogs, "read_or_assign_slots", return_value={}),
            patch.object(catalogs, "live_row_names", return_value=False),
            patch.object(catalogs, "get_kitsu_grant", return_value=None),
        ):
            unlinked = builder.build_user_manifest("fixture-user", user, schedule_recommendations=False)
        unlinked_themes = [row for row in unlinked["catalogs"] if row["id"] in (*IDS, themes.LEGACY_THEME_ID)]
        self.assertEqual(
            [(row["id"], row["name"], row["posterShape"]) for row in unlinked_themes],
            [(themes.LEGACY_THEME_ID, themes.LEGACY_THEME_NAME, "landscape")],
        )
        with (
            patch("app.services.recommendations.slots.live_row_names", return_value=False),
            patch.object(themes, "read_theme_map", return_value=old),
        ):
            _, unlinked_editor = recommendation_editor_rows(user, include_inactive_themes=True)
        self.assertIn((themes.LEGACY_THEME_ID, themes.LEGACY_THEME_NAME, "rec"), unlinked_editor)
        self.assertFalse([row for row in unlinked_editor if row[0] in IDS])

    async def test_legacy_theme_route_unions_active_themes_and_uses_first_config(self):
        app = Quart(__name__)
        app.register_blueprint(catalog_bp)
        user = {**USER, "rec_theme_rows": 2, "catalogs": [themes.LEGACY_THEME_ID]}
        path = f"/fixture-user/catalog/anime/{themes.LEGACY_THEME_ID}.json"
        first_items = [item(1), item(2)]
        second_items = [item(2), item(3)]
        with (
            patch(
                "app.routes.catalog.resolve_install",
                return_value=SimpleNamespace(user=user, legacy=False, notice_only=False, has_notice=False),
            ),
            patch("app.services.db.is_anilist_in_cooldown", return_value=False),
            patch.object(recommendations, "trigger_recommendation_update_background"),
            patch.object(
                recommendations,
                "read_theme_map",
                return_value={IDS[0]: pin(*first_items), IDS[1]: pin(*second_items)},
            ),
            patch.object(recommendations, "apply_catalog_dub_filter", side_effect=lambda metas, *_: metas),
            patch.object(recommendations, "format_catalog_metas_async", side_effect=lambda metas, *_: metas),
        ):
            response = await app.test_client().get(path)
        self.assertEqual(await response.get_json(), {"metas": [item(1), item(2), item(3)]})
        self.assertEqual(response.headers["Cache-Control"], "private, no-store")

    async def test_route_checks_visibility_and_uses_dub_before_pagination(self):
        app = Quart(__name__)
        app.register_blueprint(catalog_bp)
        user = {**USER, "rec_theme_rows": 1}
        path = f"/fixture-user/catalog/anime/{IDS[0]}/skip=1.json?limit=1"
        items = [item(1), item(2), item(3), item(4, is_adult=True)]
        with (
            patch(
                "app.routes.catalog.resolve_install",
                return_value=SimpleNamespace(user=user, legacy=False, notice_only=False, has_notice=False),
            ),
            patch("app.services.db.is_anilist_in_cooldown", return_value=False),
            patch.object(recommendations, "trigger_recommendation_update_background"),
            patch.object(recommendations, "read_theme_map", return_value={IDS[0]: pin(*items)}) as theme_read,
            patch.object(recommendations, "get_cached_recommendations") as core_read,
            patch.object(recommendations, "apply_catalog_dub_filter", side_effect=lambda metas, *_: metas[1:]) as dub,
            patch.object(recommendations, "format_catalog_metas_async", side_effect=lambda metas, *_: metas),
        ):
            response = await app.test_client().get(path)
            self.assertEqual(await response.get_json(), {"metas": [item(3)]})
            self.assertEqual(response.headers["Cache-Control"], "private, no-store")
            self.assertEqual(dub.call_args.args[0], items[:3])
            for change in (
                {"catalogs": []},
                {"rec_theme_rows": 0},
                {"enable_recommendations": False},
                {"is_guest": True},
            ):
                user.update({**USER, "rec_theme_rows": 1, "is_guest": False, **change})
                response = await app.test_client().get(path)
                self.assertEqual(await response.get_json(), {"metas": []})
                self.assertEqual(response.headers["Cache-Control"], "private, no-store")
            theme_read.assert_called_once()
            core_read.assert_not_called()
        anonymous = await app.test_client().get(f"/catalog/anime/{IDS[0]}.json")
        self.assertEqual(await anonymous.get_json(), {"metas": []})
        self.assertEqual(anonymous.headers["Cache-Control"], "private, no-store")


class ThemeSettingsTests(unittest.IsolatedAsyncioTestCase):
    def test_setup_offers_one_theme_row_by_default_for_everyone(self):
        options = {"kitsu_connected": False, "kitsu_expired": False}
        first = build_starter_lineups({}, **options, first_run=True)
        retained = build_starter_lineups({}, **options)
        self.assertEqual(first["themeRows"], 1)
        self.assertEqual(retained["themeRows"], 1)
        theme_rows = [row for row in first["lineups"][1]["rows"] if row["id"] == IDS[0]]
        self.assertEqual(len(theme_rows), 1)
        self.assertEqual(theme_rows[0]["label"], "Theme Picked for You")
        self.assertEqual(theme_rows[0]["ids"], list(IDS[:1]))
        self.assertFalse(theme_rows[0]["conditional"])
        self.assertEqual(themes.theme_count(None), 1)
        self.assertEqual(themes.theme_count(0), 0)
        self.assertEqual(themes.theme_count(True), 0)

    async def test_opt_in_reorder_uncheck_lower_and_raise_on_saved_lineup(self):
        user = {
            "uid": "fixture-user",
            "_id": "db-id",
            "manifest_token": "fixture-token",
            "allow_legacy_uid": False,
            "enable_recommendations": True,
            "catalogs": ["anisync_rec"],
            "catalogs_order": ["anisync_rec"],
        }
        with (
            isolated_configure_save(user) as documents,
            patch.object(config_form, "account_lock", side_effect=lambda _: nullcontext()),
            patch.object(config_form, "prune_theme_map") as prune,
            patch("app.services.recommendations.trigger_recommendation_update_background") as rebuild,
            patch("app.services.stremio_catalog_push.request_push") as push,
        ):
            await config_form.handle_configure_form(user, {"rec_theme_rows": "99"})
            self.assertEqual(documents.document["rec_theme_rows"], 3)
            self.assertEqual(documents.document["catalogs"], ["anisync_rec", *IDS])
            rebuild.assert_called_once_with("fixture-user", force=True)
            push.assert_called_once_with("fixture-user")
            await config_form.handle_configure_form(
                user,
                {
                    "rec_theme_rows": "3",
                    "sorted_catalogs": f"{IDS[2]},{IDS[0]},{IDS[1]},anisync_rec",
                    f"cat_{IDS[2]}": "on",
                    f"cat_{IDS[0]}": "on",
                    "cat_anisync_rec": "on",
                    "catalog_configs": '{"anisync_theme_1":{"title":"Override","audio":"dubbed"}}',
                },
            )
            self.assertEqual(documents.document["catalogs"][:3], [IDS[2], IDS[0], "anisync_rec"])
            self.assertEqual(documents.document["catalog_configs"][IDS[0]], {"audio": "dubbed"})
            await config_form.handle_configure_form(user, {"rec_theme_rows": "1"})
            prune.assert_called_with("fixture-user", 1)
            self.assertEqual(themes.visible_theme_ids(documents.document), IDS[:1])
            await config_form.handle_configure_form(
                user,
                {
                    "rec_theme_rows": "2",
                    "sorted_catalogs": f"{IDS[0]},{IDS[1]},anisync_rec",
                    f"cat_{IDS[0]}": "on",
                    "cat_anisync_rec": "on",
                },
            )
            self.assertNotIn(IDS[1], documents.document["catalogs"])
            self.assertIn(IDS[1], documents.document["catalogs_order"])
            self.assertEqual(themes.visible_theme_ids(documents.document), IDS[:1])
            await config_form.handle_configure_form(user, {"rec_theme_rows": "-2"})
            prune.assert_called_with("fixture-user", 0)
            self.assertFalse(themes.visible_theme_ids(documents.document))

    def test_setup_collapses_slots_and_themes_without_media_app_link(self):
        options = {"kitsu_connected": False, "kitsu_expired": False, "live_slots": False}
        first = build_starter_lineups({}, **options, first_run=True)
        balanced_rows = {row["id"]: row for row in first["lineups"][1]["rows"]}
        everything_rows = {row["id"]: row for row in first["lineups"][2]["rows"]}
        self.assertIn("anisync_liked", everything_rows)
        self.assertFalse(everything_rows["anisync_liked"]["conditional"])
        self.assertIn(themes.LEGACY_THEME_ID, balanced_rows)
        self.assertFalse(balanced_rows[themes.LEGACY_THEME_ID]["conditional"])
        self.assertFalse([row for row in first["lineups"][1]["rows"] if row["id"] in IDS])

    async def test_theme_template_has_stepper_when_linked_and_toggle_when_unlinked(self):
        from quart import render_template

        async with run.app.app_context():
            linked_html = await render_template(
                "configure/_recommendations.html",
                user={**USER, "rec_theme_rows": 2},
                rec_live_names=True,
                anime_genres=[],
            )
            unlinked_html = await render_template(
                "configure/_recommendations.html",
                user={**USER, "rec_theme_rows": 2},
                rec_live_names=False,
                anime_genres=[],
            )
        self.assertIn('id="rec_theme_rows" name="rec_theme_rows" min="0" max="3"', linked_html)
        self.assertNotIn('id="enable_theme_row"', linked_html)
        self.assertIn('id="enable_theme_row"', unlinked_html)
        self.assertIn('type="hidden" id="rec_theme_rows" name="rec_theme_rows"', unlinked_html)
        self.assertNotIn('min="0" max="3"', unlinked_html)
        self.assertNotIn('id="rec_item_slots"', unlinked_html)

    async def test_interrupted_prune_is_retried_before_reenabling_ids(self):
        user = {**USER, "manifest_token": "fixture-token", "allow_legacy_uid": False}
        with (
            isolated_configure_save(user) as documents,
            patch.object(config_form, "account_lock", side_effect=lambda _: nullcontext()),
            patch.object(config_form, "prune_theme_map", side_effect=[PyMongoError("fixture"), None]) as prune,
        ):
            await config_form.handle_configure_form(user, {"rec_theme_rows": "1"})
            self.assertEqual(themes.visible_theme_ids(documents.document), IDS[:1])
            await config_form.handle_configure_form(user, {"rec_theme_rows": "3"})
            self.assertEqual(themes.visible_theme_ids(documents.document), IDS)
            self.assertEqual([call.args for call in prune.call_args_list], [("fixture-user", 1)] * 2)


class TestThemeHiddenTag(unittest.IsolatedAsyncioTestCase):
    async def test_hidden_tag_excluded_from_theme_allowed_ai_and_refresh(self):
        from app.services.recommendations.pipeline import theme_rows
        from app.services.recommendations.themes import theme_allowed

        user = {
            "uid": "u_a15",
            "enable_recommendations": True,
            "rec_theme_rows": 1,
            "excluded_tags": ["Isekai"],
            "excluded_keywords": ["18+"],
        }
        self.assertFalse(theme_allowed({"genre": "Fantasy", "tag": "Isekai", "title": "Fantasy Isekai"}, user))
        self.assertFalse(theme_allowed({"genre": "Fantasy", "tag": "Magic", "title": "18+ Magic"}, user))
        self.assertTrue(theme_allowed({"genre": "Fantasy", "tag": "Magic", "title": "Fantasy Magic"}, user))

        # _validate_ai keeps 3-arg compatibility and filters hidden tags when tags is passed.
        ai_raw = {"themes": [{"kind": "core", "genre": "Fantasy", "tag": "Isekai", "title": "Other Worlds"}]}
        self.assertIn("core", theme_rows._validate_ai(ai_raw, frozenset({"Fantasy"}), []))
        self.assertNotIn("core", theme_rows._validate_ai(ai_raw, frozenset({"Fantasy"}), [], tags=frozenset({"Magic"})))

        profile = {
            ("genre", "Fantasy"): 10.0,
            ("genre", "Action"): 8.0,
            ("tag", "Isekai"): 20.0,
            ("tag", "Magic"): 15.0,
        }
        prepared = Mock(profile=profile, features={})
        fake_items = [{"id": f"kitsu:{i}", "anilist_id": str(i), "name": f"Show {i}"} for i in range(1, 10)]
        with patch.object(theme_rows, "_fill_theme", AsyncMock(return_value=fake_items)):
            result = await theme_rows.refresh_theme_rows(user, {}, {}, (set(), set(), set()), prepared, [])

        self.assertIn("anisync_theme_1", result)
        self.assertNotEqual(result["anisync_theme_1"]["tag"], "Isekai")
        self.assertEqual(result["anisync_theme_1"]["tag"], "Magic")


class TestThemeOldConfig(unittest.IsolatedAsyncioTestCase):
    async def test_legacy_theme_sort_and_shuffle_apply_to_theme_2(self):
        app = Quart(__name__)
        items = [
            {"id": "kitsu:1", "name": "B Show", "score": 7.0, "year": 2024, "type": "series", "is_adult": False, "adult_known": True},
            {"id": "kitsu:2", "name": "A Show", "score": 9.0, "year": 2024, "type": "series", "is_adult": False, "adult_known": True},
        ]
        user = {
            "uid": "u_a16",
            "enable_recommendations": True,
            "rec_theme_rows": 2,
            "catalog_configs": {
                "anisync_theme": {"sort_by": "score", "sort_order": "desc"},
            },
        }
        theme_map = {
            "anisync_theme_2": {"genre": "Action", "tag": "Magic", "title": "Action Magic", "items": list(items)},
        }
        with (
            patch.object(rec_route, "read_theme_map", return_value=theme_map),
            patch.object(rec_route, "trigger_recommendation_update_background"),
            patch.object(rec_route, "apply_catalog_dub_filter", AsyncMock(side_effect=lambda m, *a, **k: m)),
            patch.object(rec_route, "apply_content_filters", AsyncMock(side_effect=lambda m, *a, **k: m)),
            patch.object(rec_route, "format_catalog_metas_async", AsyncMock(side_effect=lambda m, *a, **k: m)),
        ):
            async with app.test_request_context("/u_a16/catalog/anime/anisync_theme_2.json"):
                resp = await rec_route.handle_recommendations_catalog(
                    user, "u_a16", "anime", "anisync_theme_2", {},
                )
            async with app.test_request_context("/u_a16/catalog/anime/anisync_theme_3.json"):
                resp_out = await rec_route.handle_recommendations_catalog(
                    user, "u_a16", "anime", "anisync_theme_3", {},
                )
        metas = (await resp.get_json())["metas"]
        self.assertEqual([m["id"] for m in metas], ["kitsu:2", "kitsu:1"])
        self.assertEqual((await resp_out.get_json())["metas"], [])


class TestThemeShownInCatalogs(unittest.IsolatedAsyncioTestCase):

    async def test_theme_rows_apply_shown_in_catalogs_exclusions(self):
        # 10 candidates, 4 of which have excluded genre Comedy -> leaves 6 (< MIN_THEME_ITEMS=8)
        media = [
            {
                "id": 100 + i,
                "idMal": 200 + i,
                "title": {"english": f"Show {i}", "romaji": f"Show {i}"},
                "genres": ["Action", "Comedy"] if i < 4 else ["Action"],
                "tags": [{"name": "Fantasy", "rank": 80}],
                "format": "TV",
                "status": "FINISHED",
                "episodes": 12,
                "averageScore": 80,
                "popularity": 10000 - i,
                "coverImage": {"large": f"https://img/{i}.jpg"},
                "startDate": {"year": 2022, "month": 1, "day": 1},
            }
            for i in range(10)
        ]
        prepared = types.SimpleNamespace(
            features={m["id"]: m for m in media},
            profile={("genre", "Action"): 1.0},
        )
        user = {"excluded_genres": ["Comedy"], "hide_nsfw": True}
        row = {"kind": "core", "genre": "Action", "tag": "Fantasy"}
        with (
            patch.object(theme_rows, "get_discovery_page", AsyncMock(return_value=(media, False))),
            patch.object(theme_rows, "bulk_resolve_to_kitsu", AsyncMock(return_value={})),
            patch.object(theme_rows, "matches_filters", return_value=True),
        ):
            items = await theme_rows._select_theme_items(
                row=row,
                user=user,
                watched=(set(), set(), set(), set()),
                prepared=prepared,
                used=set(),
                other_rows=set(),
                listed=set(),
                page=media,
            )
        self.assertEqual(len(items), 6)
        self.assertTrue(all("Comedy" not in (it.get("genres") or []) for it in items))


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


class ThemeRowsFollowFiltersTests(unittest.IsolatedAsyncioTestCase):
    async def test_short_or_excluded_pin_is_swapped_for_a_theme_that_fills(self):
        from datetime import UTC, datetime
        from types import SimpleNamespace
        from unittest.mock import patch

        from app.services.recommendations import themes
        from app.services.recommendations.pipeline import theme_rows

        profile = {("genre", "Comedy"): 0.6, ("genre", "Drama"): 0.5, ("tag", "Philosophy"): 0.6, ("tag", "School"): 0.5}
        prepared = SimpleNamespace(profile=profile, features={})
        pinned = {
            "kind": "core", "genre": "Comedy", "tag": "Philosophy", "title": "Philosophy Comedy", "source": "auto",
            "assigned_at": datetime(2025, 1, 1, tzinfo=UTC), "items": [{"id": "anilist:1", "name": "A"}],
        }
        user = {"uid": "u", "enable_recommendations": True, "rec_theme_rows": 1, "catalogs": [themes.THEME_IDS[0]],
                "rec_excluded_series_genres": ["Comedy"]}
        self.assertFalse(themes.theme_allowed(pinned, user))
        full = [{"id": f"anilist:{i}", "name": f"T{i}"} for i in range(10, 18)]

        async def fill(row, *_):
            self.assertNotEqual(row["genre"], "Comedy")
            return full

        with patch.object(theme_rows, "_fill_theme", side_effect=fill):
            rows = await theme_rows.refresh_theme_rows(
                user, {themes.THEME_IDS[0]: pinned}, {}, (set(), set(), set(), set()), prepared, []
            )
        row = rows[themes.THEME_IDS[0]]
        self.assertEqual(row["genre"], "Drama")
        self.assertEqual(len(row["items"]), theme_rows.MIN_THEME_ITEMS)

    async def test_pin_is_kept_when_no_replacement_fills(self):
        from datetime import UTC, datetime
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, patch

        from app.services.recommendations import themes
        from app.services.recommendations.pipeline import theme_rows

        pinned = {"kind": "core", "genre": "Drama", "tag": "School", "title": "School Drama", "source": "auto",
                  "assigned_at": datetime(2025, 1, 1, tzinfo=UTC), "items": []}
        user = {"uid": "u", "enable_recommendations": True, "rec_theme_rows": 1, "catalogs": [themes.THEME_IDS[0]]}
        prepared = SimpleNamespace(profile={("genre", "Drama"): 0.5, ("tag", "School"): 0.5, ("tag", "Music"): 0.4},
                                   features={})
        short = [{"id": "anilist:1", "name": "A"}]
        with patch.object(theme_rows, "_fill_theme", AsyncMock(return_value=short)):
            rows = await theme_rows.refresh_theme_rows(
                user, {themes.THEME_IDS[0]: pinned}, {}, (set(), set(), set(), set()), prepared, []
            )
        self.assertEqual(rows[themes.THEME_IDS[0]]["title"], "School Drama")
        self.assertEqual(rows[themes.THEME_IDS[0]]["items"], short)
