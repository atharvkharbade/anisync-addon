"""Recommendation backup sources: MAL client ID, outage fallbacks, lite features, Jikan search."""

import tests  # noqa: F401  isort: skip

import unittest
from unittest.mock import AsyncMock, Mock, patch

import httpx

from datetime import UTC, datetime, timedelta

from app.api import anilist
from app.api import mal as mal_api
from app.services.recommendations import cache, fetchers, jikan_source, shared_cache
from app.services.recommendations.pipeline import slot_rows
from config import Config


def mal_node(mid, **fields):
    return {"node": {"id": mid, "title": f"Show {mid}", **fields}, "num_recommendations": 3}


class MalRecommendationTests(unittest.IsolatedAsyncioTestCase):
    async def test_no_token_uses_client_id_with_full_fields_and_shared_cache(self):
        rows = [mal_node(5, genres=[{"name": "Drama"}], nsfw="white", start_season={"year": 2020})]
        with (
            patch.object(fetchers, "cached_seed_rows", return_value={}) as cached,
            patch.object(fetchers, "save_seed_rows") as save,
            patch.object(mal_api, "_mal_public_get", AsyncMock(return_value={"recommendations": rows})) as public,
            patch.object(Config, "MAL_CLIENT_ID", "client"),
            patch("app.api.jikan.get_anime_recommendations", AsyncMock()) as jikan,
        ):
            items = await fetchers.get_mal_recommendations_for_id(None, "1", fetchers.MalBudget())
        self.assertEqual(items, rows)
        self.assertEqual(cached.call_args.args[0], ["malv2:1"])
        path, params = public.await_args.args
        self.assertEqual(path, "/anime/1")
        self.assertIn("genres", params["fields"])
        save.assert_called_once_with({"malv2:1": rows})
        jikan.assert_not_awaited()

    async def test_linked_user_still_uses_their_token(self):
        response = httpx.Response(200, json={"recommendations": [mal_node(6)]}, request=httpx.Request("GET", "http://x"))
        client = Mock(get=AsyncMock(return_value=response))
        with (
            patch.object(fetchers, "cached_seed_rows", return_value={}),
            patch.object(fetchers, "save_seed_rows"),
            patch.object(fetchers, "get_client", return_value=client),
            patch.object(mal_api, "_mal_public_get", AsyncMock()) as public,
        ):
            items = await fetchers.get_mal_recommendations_for_id("user-token", "1")
        self.assertEqual(items, [mal_node(6)])
        self.assertEqual(client.get.await_args.kwargs["headers"], {"Authorization": "Bearer user-token"})
        public.assert_not_awaited()

    async def test_rate_limit_stops_mal_for_the_rebuild_and_caches_nothing(self):
        limited = httpx.HTTPStatusError(
            "429", request=httpx.Request("GET", "http://x"), response=httpx.Response(429),
        )
        budget = fetchers.MalBudget()
        with (
            patch.object(fetchers, "cached_seed_rows", return_value={}),
            patch.object(fetchers, "save_seed_rows") as save,
            patch.object(mal_api, "_mal_public_get", AsyncMock(side_effect=limited)) as public,
            patch.object(Config, "MAL_CLIENT_ID", "client"),
        ):
            first = await fetchers.get_mal_recommendations_for_id(None, "1", budget)
            second = await fetchers.get_mal_recommendations_for_id(None, "2", budget)
        self.assertEqual((first, second), ([], []))
        self.assertEqual(public.await_count, 1)
        save.assert_not_called()

    async def test_budget_caps_uncached_calls_but_not_cache_hits(self):
        budget = fetchers.MalBudget(calls=2)
        with (
            patch.object(fetchers, "cached_seed_rows", side_effect=lambda keys: (
                {keys[0]: [mal_node(9)]} if keys[0] == "malv2:hit" else {}
            )),
            patch.object(fetchers, "save_seed_rows"),
            patch.object(mal_api, "_mal_public_get", AsyncMock(return_value={"recommendations": []})) as public,
            patch.object(Config, "MAL_CLIENT_ID", "client"),
        ):
            for mid in ("a", "b", "c", "hit"):
                await fetchers.get_mal_recommendations_for_id(None, mid, budget)
        self.assertEqual(public.await_count, 2)

    async def test_no_client_id_and_no_token_skips_mal(self):
        with (
            patch.object(fetchers, "cached_seed_rows", return_value={}),
            patch.object(mal_api, "_mal_public_get", AsyncMock()) as public,
            patch.object(Config, "MAL_CLIENT_ID", ""),
        ):
            self.assertEqual(await fetchers.get_mal_recommendations_for_id(None, "1"), [])
        public.assert_not_awaited()

    async def test_public_mal_requests_follow_same_host_redirects_only(self):
        seen = []

        async def handler(request):
            seen.append(str(request.url))
            if request.url.path == "/v2/anime/1":
                return httpx.Response(307, headers={"Location": f"{mal_api.BASE_URL}/anime/1/?fields=x"})
            if request.url.path == "/v2/anime/2":
                return httpx.Response(307, headers={"Location": "https://elsewhere.invalid/steal"})
            return httpx.Response(200, json={"ok": True})

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            with patch.object(mal_api, "get_client", return_value=client), patch.object(mal_api, "_client_id", return_value="c"):
                self.assertEqual(await mal_api._mal_public_get("/anime/1", {}), {"ok": True})
                with self.assertRaises(httpx.HTTPStatusError):
                    await mal_api._mal_public_get("/anime/2", {})
        self.assertFalse(any("elsewhere" in url for url in seen))


def full_node(mid, **fields):
    return {
        "id": mid, "title": f"Title #{mid}", "genres": [{"name": "Drama"}], "start_season": {"year": 2019},
        "media_type": "tv", "nsfw": "white", "mean": 8.1, "popularity": 300, "status": "finished_airing",
        "num_episodes": 12, "average_episode_duration": 1440, **fields,
    }


class AniListDownTests(unittest.IsolatedAsyncioTestCase):
    async def test_features_fall_back_to_the_cache_and_mark_the_rebuild(self):
        cached = [{"_id": 1, "mal_id": None, "media": {"id": 1, "genres": ["Drama"]}}]
        with (
            patch.object(shared_cache, "anime_features", Mock(find=Mock(return_value=cached))),
            patch.object(anilist, "_gql", AsyncMock(side_effect=anilist.AnilistRecommendationDeferred("down"))),
            shared_cache.tracking_degraded(),
        ):
            features = await shared_cache.get_features([1, 2])
            reasons = shared_cache.degraded_reasons()
        self.assertEqual(features, {1: {"id": 1, "genres": ["Drama"]}})
        self.assertEqual(reasons, ["features"])

    async def test_seeds_use_mal_then_jikan_and_discovery_failure_is_survived(self):
        history = {
            "1": {"anilist_id": "1", "mal_id": "101", "title": "Seed", "status": "completed", "rating": 9,
                  "updated_at": datetime.now(UTC)},
        }
        features = {1: {"id": 1, "idMal": 101, "format": "TV", "genres": ["Drama"], "relations": {"edges": []}}}
        jikan_rows = [{"node": full_node(500 + i), "num_recommendations": 5} for i in range(6)]
        down = anilist.AnilistRecommendationDeferred("down")

        async def hydrate(groups, known):
            return known

        with (
            patch.object(slot_rows, "_history_features", AsyncMock(return_value=features)),
            patch.object(slot_rows, "get_anilist_recommendations_bulk", AsyncMock(side_effect=down)),
            patch.object(slot_rows, "get_mal_recommendations_for_id", AsyncMock(return_value=[])) as mal,
            patch.object(slot_rows, "jikan_seed_recommendations", AsyncMock(return_value=jikan_rows)) as jikan,
            patch.object(slot_rows, "discover_top_picks", AsyncMock(side_effect=down)),
            patch.object(slot_rows, "hydrate_candidates", AsyncMock(side_effect=hydrate)),
            patch.object(slot_rows, "excluded_by_user", return_value=False),
            shared_cache.tracking_degraded(),
        ):
            prepared = await slot_rows.prepare_seed_recommendations({}, history, (set(), set(), set(), set()), [], [])
            reasons = shared_cache.degraded_reasons()
        self.assertEqual(reasons, ["anilist_seeds", "discovery"])
        self.assertEqual([call.args[1] for call in mal.await_args_list], ["101"])
        self.assertEqual(jikan.await_args.args[0], "101")
        # The Jikan titles have no AniList data, but still make a named row as lite titles.
        row_ids = [item["mal_id"] for row in prepared.slot_candidates for item in row["items"]]
        self.assertEqual(sorted(row_ids), [str(500 + i) for i in range(6)])

    def test_degraded_rebuild_goes_stale_after_an_hour(self):
        signature = cache.recommendation_signature({})
        row = {"schema_version": cache.CACHE_SCHEMA_VERSION, "settings_signature": signature,
               "last_updated": datetime.now(UTC) - timedelta(hours=2)}
        self.assertTrue(cache.is_fresh(row, signature=signature))
        self.assertFalse(cache.is_fresh({**row, "degraded": ["features"]}, signature=signature))
        self.assertTrue(cache.is_fresh({**row, "degraded": []}, signature=signature))


class LiteCandidateTests(unittest.TestCase):
    def test_mal_genres_split_into_anilist_genres_and_tags(self):
        from app.services.recommendations.mal_vocab import split_mal_genres

        genres, tags = split_mal_genres(["Action", "Suspense", "School", "Mecha", "Award Winning", "Gourmet", "Seinen"])
        self.assertEqual(genres, ["Action", "Thriller", "Mecha"])
        self.assertEqual([tag["name"] for tag in tags], ["School", "Food", "Seinen"])

    def test_lite_items_carry_filters_data_and_skip_continuations(self):
        from app.services.recommendations.pipeline import candidates

        rows = [
            {"source": "mal", "media": full_node(9, genres=[{"name": "Drama"}, {"name": "School"}]), "votes": 1,
             "anilist_id": None, "mal_id": 9},
            {"source": "mal", "media": full_node(10, title="Show Season 2"), "votes": 1, "anilist_id": None, "mal_id": 10},
            {"source": "mal", "media": full_node(11, title="Show II"), "votes": 1, "anilist_id": None, "mal_id": 11},
        ]
        items = candidates.prepared_items(rows, {}, {}, {})
        self.assertEqual([item["mal_id"] for item in items], ["9"])
        item = items[0]
        self.assertEqual((item["lite"], item["franchise"], item["genres"], item["tags"]), (True, -9, ["Drama"], ["School"]))
        self.assertEqual((item["adult_known"], item["year"], item["popularity_source"]), (True, 2019, "mal"))

    def test_titles_with_anilist_features_are_not_lite(self):
        from app.services.recommendations.pipeline import candidates

        media = {"id": 3, "idMal": 30, "title": {"english": "Known"}, "genres": ["Drama"], "isAdult": False}
        rows = [{"source": "anilist", "media": media, "votes": 1, "anilist_id": 3, "mal_id": 30}]
        item = candidates.prepared_items(rows, {3: media}, {3: 3}, {})[0]
        self.assertEqual((item["lite"], item["franchise"]), (False, 3))


class JikanSourceTests(unittest.IsolatedAsyncioTestCase):
    def test_jikan_entry_becomes_a_mal_node(self):
        node = jikan_source.jikan_to_mal_node({
            "mal_id": 7, "title": "T", "title_english": "E", "type": "TV Special", "year": 2021, "season": "fall",
            "genres": [{"name": "Drama"}], "themes": [{"name": "School"}], "demographics": [{"name": "Seinen"}],
            "rating": "Rx - Hentai", "duration": "1 hr 5 min", "status": "Finished Airing", "popularity": 900,
            "score": 7.5, "episodes": 1, "images": {"jpg": {"large_image_url": "L", "image_url": "M"}},
        })
        self.assertEqual([genre["name"] for genre in node["genres"]], ["Drama", "School", "Seinen"])
        self.assertEqual((node["nsfw"], node["media_type"], node["average_episode_duration"]), ("black", "tv_special", 3900))
        self.assertEqual((node["start_season"]["year"], node["status"], node["main_picture"]["large"]),
                         (2021, "finished_airing", "L"))
        self.assertEqual(jikan_source.jikan_nsfw("PG-13 - Teens 13 or older"), "white")
        self.assertEqual(jikan_source.jikan_nsfw("R+ - Mild Nudity"), "gray")

    async def test_seed_recs_keep_mapped_bare_detail_unmapped_and_skip_seen(self):
        recs = [{"entry": {"mal_id": mid, "title": f"T{mid}"}, "votes": votes}
                for mid, votes in ((1, 9), (2, 8), (3, 7), (4, 6))]
        budget = jikan_source.JikanBudget(details=1)
        with (
            patch.object(jikan_source, "cached_seed_rows", return_value={}),
            patch.object(jikan_source, "save_seed_rows") as save,
            patch.object(jikan_source.jikan, "get_anime_recommendations", AsyncMock(return_value=recs)),
            patch.object(jikan_source.jikan, "get_anime_by_id", AsyncMock(return_value={"mal_id": 3, "title": "Full"})) as details,
            patch.object(jikan_source, "mapped_mal_ids", return_value={1}),
        ):
            rows = await jikan_source.jikan_seed_recommendations("50", {"2"}, budget)
        # 1 is mapped (bare), 2 is seen, 3 gets details, 4 is over the detail budget.
        self.assertEqual([row["node"]["id"] for row in rows], [1, 3])
        self.assertEqual(rows[1]["node"]["title"], "Full")
        self.assertEqual(details.await_count, 1)
        self.assertEqual(save.call_args.kwargs["days"], jikan_source.SEED_CACHE_DAYS)
        self.assertEqual(list(save.call_args.args[0]), ["jikan:50"])


class JikanSearchFallbackTests(unittest.IsolatedAsyncioTestCase):
    def test_search_params_need_every_name_mapped_and_only_send_sfw_true(self):
        hidden = jikan_source.jikan_search_params(["Drama", "School"], hide_nsfw=True, order_by="score")
        self.assertEqual(hidden, {"genres": "8,23", "order_by": "score", "sort": "desc", "sfw": "true"})
        allowed = jikan_source.jikan_search_params(["Drama"], hide_nsfw=False, order_by="members")
        self.assertNotIn("sfw", allowed)
        self.assertIsNone(jikan_source.jikan_search_params(["Drama", "Ensemble Cast"], hide_nsfw=True, order_by="score"))
        self.assertEqual(jikan_source.jikan_search_params(["Thriller"], hide_nsfw=True, order_by="score")["genres"], "41")

    async def test_search_maps_to_cached_anilist_features_and_respects_the_budget(self):
        pages = {
            1: {"data": [{"mal_id": 1}, {"mal_id": 2}], "pagination": {"has_next_page": True}},
            2: {"data": [{"mal_id": 3}], "pagination": {"has_next_page": True}},
        }
        store = Mock(find_one=Mock(return_value=None), update_one=Mock())
        with (
            patch.object(jikan_source, "discovery", store),
            patch.object(jikan_source.jikan, "_jikan_request", AsyncMock(side_effect=lambda _e, params: pages[params["page"]])) as request,
            patch.object(jikan_source, "get_features", AsyncMock(side_effect=lambda ids, **_k: {i: {"id": 100 + i} for i in ids if i != 2})) as features,
            jikan_source.jikan_rebuild_budget(),
        ):
            jikan_source.current_budget().pages = 2
            media = await jikan_source.jikan_search_media("/anime", {"genres": "8"}, lambda found: False)
            self.assertEqual(jikan_source.current_budget().pages, 0)
        # MAL 2 has no cached AniList features, so it's left out; the budget stops paging at 2.
        self.assertEqual(media, [{"id": 101}, {"id": 103}])
        # AniList already failed, so features come from the cache only.
        self.assertEqual({call.kwargs["max_batches"] for call in features.await_args_list}, {0})
        self.assertEqual(request.await_count, 2)
        self.assertEqual(store.update_one.call_count, 2)

    async def test_discovery_uses_the_fallback_only_when_the_first_page_fails(self):
        fallback = AsyncMock(return_value=[{"id": 9}])
        down = anilist.AnilistRecommendationDeferred("down")
        with patch.object(shared_cache, "get_discovery_page", AsyncMock(side_effect=down)), shared_cache.tracking_degraded():
            items = await shared_cache.collect_discovery("k", "q", {}, ("Page",), "media", lambda got: False, fallback)
            reasons = shared_cache.degraded_reasons()
        self.assertEqual((items, reasons), ([{"id": 9}], ["discovery"]))

        with patch.object(shared_cache, "get_discovery_page", AsyncMock(side_effect=[([{"id": 1}], True), down])):
            items = await shared_cache.collect_discovery("k", "q", {}, ("Page",), "media", lambda got: False, fallback)
        self.assertEqual(items, [{"id": 1}])
        self.assertEqual(fallback.await_count, 1)

    async def test_theme_row_falls_back_to_jikan_for_mapped_pairs_only(self):
        from types import SimpleNamespace

        from app.services.recommendations.pipeline import theme_rows

        def media(aid):
            return {"id": aid, "idMal": aid + 1000, "title": {"english": f"Theme #{aid}"}, "genres": ["Drama"],
                    "tags": [{"name": "School", "rank": 90}], "format": "TV", "isAdult": False, "averageScore": 80,
                    "popularity": 30000, "seasonYear": 2020, "status": "FINISHED", "relations": {"edges": []},
                    "description": "Synopsis"}

        down = anilist.AnilistRecommendationDeferred("down")
        prepared = SimpleNamespace(profile={}, features={})
        row = {"genre": "Drama", "tag": "School", "kind": "core", "title": "School Drama", "source": "auto"}
        with (
            patch.object(theme_rows, "get_discovery_page", AsyncMock(side_effect=down)),
            patch.object(theme_rows, "jikan_search_media", AsyncMock(return_value=[media(i) for i in range(1, 11)])) as search,
            patch.object(theme_rows, "bulk_resolve_to_kitsu", AsyncMock(return_value={})),
            shared_cache.tracking_degraded(),
        ):
            items = await theme_rows._fill_theme(row, {"hide_nsfw": True}, (set(), set(), set(), set()), prepared, set(), set())
            reasons = shared_cache.degraded_reasons()
        self.assertEqual(len(items), 10)
        self.assertEqual(search.await_args.args[1]["genres"], "8,23")
        self.assertEqual(reasons, ["themes"])

        unmapped = {**row, "tag": "Ensemble Cast"}
        with (
            patch.object(theme_rows, "get_discovery_page", AsyncMock(side_effect=down)),
            patch.object(theme_rows, "jikan_search_media", AsyncMock()) as search,
            self.assertRaises(anilist.AnilistRecommendationDeferred),
        ):
            await theme_rows._fill_theme(unmapped, {}, (set(), set(), set(), set()), prepared, set(), set())
        search.assert_not_awaited()


class DiscoveryIsolationTests(unittest.IsolatedAsyncioTestCase):
    async def test_one_failing_search_keeps_the_others(self):
        from app.services.recommendations.pipeline import top_picks

        down = anilist.AnilistRecommendationDeferred("down")
        calls = []

        async def collect(key, query, variables, path, items_key, enough, fallback=None):
            calls.append((key.split(":")[0], fallback is not None))
            if key.startswith(("top:v2:[\"tag\"", "studio")):
                raise down
            return [{"id": len(calls)}]

        profile = {("genre", "Drama"): 1.0, ("tag", "Ensemble Cast"): 0.9, ("tag", "School"): 0.8, ("studio", "4"): 0.7}
        with patch.object(top_picks, "collect_discovery", side_effect=collect), shared_cache.tracking_degraded():
            discovered, recent = await top_picks.discover_top_picks(profile, datetime(2026, 12, 14, tzinfo=UTC), hide_nsfw=True)
            reasons = shared_cache.degraded_reasons()
        # Genre kept, tag and studio lost, both seasons still searched.
        self.assertEqual(len(discovered), 1)
        self.assertEqual(len(recent), 2)
        self.assertEqual([kind for kind, _ in calls], ["top", "top", "studio", "season", "season"])
        self.assertEqual(reasons, ["discovery"])

    def test_tag_fallback_uses_the_first_value_with_a_mal_match(self):
        from app.services.recommendations.pipeline import top_picks

        self.assertEqual(top_picks._first_mapped(["Ensemble Cast", "School"]), ["School"])
        self.assertEqual(top_picks._first_mapped(["Ensemble Cast"]), [])


class FavoritesFillTests(unittest.TestCase):
    def test_short_favorites_pad_with_popular_then_their_own_top_picks_titles(self):
        from app.services.recommendations.pipeline.orchestrator import fill_favorites

        def item(n):
            return {"id": f"kitsu:{n}", "anilist_id": str(n)}

        own = [item(n) for n in range(1, 21)]
        shown = own[:18]
        pool = [item(n) for n in (100, 101, 1)]
        favorites = fill_favorites(own, shown, pool)
        ids = [entry["anilist_id"] for entry in favorites]
        # 2 unshown own, then the unshown popular titles, then own titles Top Picks also shows.
        self.assertEqual(ids[:4], ["19", "20", "100", "101"])
        self.assertEqual(len(ids), 15)
        self.assertEqual(ids[4:], [str(n) for n in range(1, 12)])

    def test_enough_unshown_favorites_are_not_padded(self):
        from app.services.recommendations.pipeline.orchestrator import fill_favorites

        own = [{"id": f"kitsu:{n}", "anilist_id": str(n)} for n in range(40)]
        self.assertEqual(len(fill_favorites(own, own[:10], [])), 30)


class JikanMirrorCooldownTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        from app.api import jikan

        jikan._unreachable_until.clear()
        self.addCleanup(jikan._unreachable_until.clear)

    async def test_an_unreachable_mirror_is_skipped_until_its_cooldown_ends(self):
        from app.api import jikan

        calls = []

        async def handler(request):
            calls.append(request.url.host)
            if request.url.host == "dead.test":
                raise httpx.ConnectTimeout("down", request=request)
            return httpx.Response(200, json={"data": []})

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            with (
                patch.object(jikan, "get_client", return_value=client),
                patch.object(jikan, "get_jikan_endpoints", return_value=["https://live.test/v4", "https://dead.test/v4"]),
            ):
                await jikan._jikan_request("/anime/1/recommendations")
                await jikan._jikan_request("/anime/2/recommendations")
                self.assertEqual(calls, ["live.test", "dead.test", "live.test"])
                with patch.object(jikan.time, "monotonic", return_value=jikan.time.monotonic() + 301):
                    await jikan._jikan_request("/anime/3/recommendations")
        self.assertEqual(calls[-2:], ["live.test", "dead.test"])

    async def test_all_mirrors_cooling_down_are_still_tried(self):
        from app.api import jikan

        jikan._unreachable_until.update({"https://a.test/v4": jikan.time.monotonic() + 100})
        self.assertEqual(jikan._reachable(["https://a.test/v4"]), ["https://a.test/v4"])


if __name__ == "__main__":
    unittest.main()
