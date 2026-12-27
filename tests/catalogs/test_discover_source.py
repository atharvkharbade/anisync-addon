import tests  # noqa: F401  isort: skip

import datetime
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock, patch

from app.api import anilist, mal
from app.factory import create_app
from app.routes.catalog.discovery import builder, handler
from app.routes.catalog.discovery.builder import map_mal_ranking_to_metas
from app.routes.catalog.discovery.handler import handle_discovery_catalog
from app.routes.ui.config_form import handle_configure_form


class _FakeDiscoveryCol:
    def __init__(self, docs):
        self._docs = docs

    def find_one(self, query, projection=None):
        cid = query.get("catalog_id")
        src = query.get("source")
        for doc in self._docs:
            if doc.get("catalog_id") != cid:
                continue
            if isinstance(src, dict) and src.get("$exists") is False:
                if "source" not in doc:
                    return doc
            elif src is not None:
                if doc.get("source") == src:
                    return doc
            else:
                return doc
        return None

    def find(self, query, projection=None):
        cids = (query.get("catalog_id") or {}).get("$in") or []
        src = query.get("source")
        out = []
        for doc in self._docs:
            if doc.get("catalog_id") not in cids:
                continue
            if isinstance(src, dict) and src.get("$exists") is False:
                if "source" not in doc:
                    out.append(doc)
            elif src is not None:
                if doc.get("source") == src:
                    out.append(doc)
        return out


class TestDiscoverSource(unittest.IsolatedAsyncioTestCase):
    async def test_discover_source_saved_and_validated_for_users_and_guests(self):
        app = create_app()
        saved_payloads = []

        def fake_save(original, draft, form, edit_kitsu, migrated):
            saved_payloads.append(draft.get("discover_source"))
            return draft, 200

        async with app.test_request_context("/configure", method="POST", headers={"Accept": "application/json"}):
            with patch("app.routes.ui.config_form._save_preferences", side_effect=fake_save), patch(
                "app.routes.ui.config_form.invalidate_user_watchlist_cache"
            ):
                # Signed-in user valid value
                await handle_configure_form({"uid": "u1"}, {"discover_source": "mal"})
                # Guest user valid value
                await handle_configure_form({"uid": "guest_1", "is_guest": True}, {"discover_source": "anilist"})
                # Invalid value falls back to blend
                await handle_configure_form({"uid": "guest_1", "is_guest": True}, {"discover_source": "bogus"})

        self.assertEqual(saved_payloads, ["mal", "anilist", "blend"])

    async def test_handler_picks_source_doc_and_falls_back_to_blend(self):
        app = create_app()
        future = datetime.datetime.now(datetime.UTC).replace(tzinfo=None) + datetime.timedelta(hours=6)
        col = _FakeDiscoveryCol(
            [
                {"catalog_id": "anisync_trending", "metas": [{"id": "kitsu:1", "name": "BlendShow", "kitsu_id": "1"}], "expires_at": future},
                {"catalog_id": "anisync_trending", "source": "mal", "metas": [{"id": "kitsu:2", "name": "MalShow", "kitsu_id": "2"}], "expires_at": future},
                {"catalog_id": "anisync_spotlight", "metas": [{"id": "kitsu:9", "name": "SpotBlend", "kitsu_id": "9"}], "expires_at": future},
                {"catalog_id": "anisync_spotlight", "source": "mal", "metas": [{"id": "kitsu:10", "name": "SpotMal", "kitsu_id": "10"}], "expires_at": future},
            ]
        )
        fake_db = MagicMock()
        fake_db.get_collection.return_value = col

        async with app.test_request_context("/u1/catalog/anime/anisync_trending.json"):
            with patch("app.routes.catalog.discovery.handler.db", fake_db), patch(
                "app.routes.catalog.discovery.handler.apply_catalog_dub_filter", new=AsyncMock(side_effect=lambda m, u, c: m)
            ), patch(
                "app.routes.catalog.discovery.handler.format_catalog_metas_async", new=AsyncMock(side_effect=lambda m, u, t, c: m)
            ):
                # MAL source picks MAL doc
                resp_mal = await handle_discovery_catalog(
                    {"uid": "u1", "enable_discovery_catalogs": True, "discover_source": "mal"},
                    "u1", "anime", "anisync_trending", {},
                )
                self.assertEqual((await resp_mal.get_json())["metas"][0]["name"], "MalShow")

                # AniList source missing -> falls back to blend doc
                resp_al = await handle_discovery_catalog(
                    {"uid": "u1", "enable_discovery_catalogs": True, "discover_source": "anilist"},
                    "u1", "anime", "anisync_trending", {},
                )
                self.assertEqual((await resp_al.get_json())["metas"][0]["name"], "BlendShow")

                # Spotlight stays on blend even when discover_source == mal
                resp_spot = await handle_discovery_catalog(
                    {"uid": "u1", "enable_discovery_catalogs": True, "discover_source": "mal"},
                    "u1", "anime", "anisync_spotlight", {},
                )
                self.assertEqual((await resp_spot.get_json())["metas"][0]["name"], "SpotBlend")

    def test_map_mal_ranking_to_metas_and_trending_season_filter(self):
        items = [
            {
                "node": {
                    "id": 100,
                    "title": "Sousou no Frieren",
                    "alternative_titles": {"en": "Frieren", "ja": "葬送のフリーレン"},
                    "main_picture": {"large": "https://cdn.myanimelist.net/frieren.jpg"},
                    "mean": 9.3,
                    "num_episodes": 28,
                    "media_type": "tv",
                    "start_date": "2026-10-01",
                    "start_season": {"year": 2026, "season": "fall"},
                    "genres": [{"name": "Fantasy"}],
                }
            },
            {
                "node": {
                    "id": 200,
                    "title": "Old Long Runner",
                    "main_picture": {"large": "https://cdn.myanimelist.net/old.jpg"},
                    "start_season": {"year": 1999, "season": "fall"},
                }
            },
            {
                "node": {
                    "id": 300,
                    "title": "Unmapped Show",
                    "start_season": {"year": 2026, "season": "fall"},
                }
            },
        ]
        kitsu_map = {"mal:100": "45001", "mal:200": "45002"}

        all_metas = map_mal_ranking_to_metas(items, kitsu_map)
        self.assertEqual([m["id"] for m in all_metas], ["kitsu:45001", "kitsu:45002"])
        self.assertEqual(all_metas[0]["name"], "Frieren")
        self.assertEqual(all_metas[0]["score"], 9.3)

        trending_metas = map_mal_ranking_to_metas(
            items, kitsu_map, allowed_seasons={(2026, "fall"), (2026, "summer")}
        )
        self.assertEqual([m["id"] for m in trending_metas], ["kitsu:45001"])


class TestDiscoverSourceRebuild(unittest.IsolatedAsyncioTestCase):
    async def test_seasonal_cold_rebuild_uses_selected_source_and_blend_subrow(self):
        app = create_app()
        name = "anisync_seasonal"
        docs = {(name, "anilist"): {"metas": [{"id": "anilist:1"}]}}

        def find_one(query):
            source = query["source"]
            return docs.get((query["catalog_id"], source if isinstance(source, str) else None))

        user = {"uid": "owner", "enable_discovery_catalogs": True, "discover_source": "mal", "hide_nsfw": False}
        async with app.test_request_context("/owner/catalog/anime/anisync_seasonal.json"):
            with (
                patch.object(handler.db, "get_collection", return_value=Mock(find_one=Mock(side_effect=find_one))),
                patch.object(handler, "trigger_discovery_catalogs_prefetch") as trigger,
                patch.object(handler, "format_catalog_metas_async", new=AsyncMock(side_effect=lambda metas, *_: metas)),
            ):
                # Cold miss returns [] with short cache headers and triggers background refresh.
                cold = await handler.handle_discovery_catalog(user, "owner", "anime", name, {"genre": "Fall"})
                self.assertEqual((await cold.get_json())["metas"], [])
                self.assertIn("max-age=30", cold.headers.get("Cache-Control", ""))
                trigger.assert_called_once_with(wake=True)

                # Once the background rebuild populates the cache, the selected source and blend sub-row are served.
                docs[(name, "mal")] = {"metas": [{"id": "mal:1", "season": "FALL"}]}
                docs[(name + ":Fall", None)] = {"metas": [{"id": "kitsu:1"}]}
                docs[(name + ":Summer", None)] = {"metas": [{"id": "kitsu:2"}]}
                for season, expected in (("Fall", "mal:1"), ("Summer", "kitsu:2")):
                    req = await handler.handle_discovery_catalog(user, "owner", "anime", name, {"genre": season})
                    self.assertEqual((await req.get_json())["metas"][0]["id"], expected)

    async def test_jikan_trending_fallback_uses_only_current_and_previous_seasons(self):
        now = datetime.datetime.now(datetime.UTC)
        season = ("WINTER", "SPRING", "SUMMER", "FALL")[(now.month - 1) // 3]
        prev_year, prev_season = builder._prev_season_pair(now.year, season)
        airing = [
            {"mal_id": 1, "year": 1999, "season": "fall"},
            {"mal_id": 2, "year": now.year, "season": season.lower()},
            {"mal_id": 3, "year": prev_year, "season": prev_season.lower()},
        ]
        supplemental = dict.fromkeys((
            "jikan_pop", "jikan_top", "jikan_movies", "jikan_season_now", "jikan_schedule", "jikan_fav",
            "kitsu_pop", "kitsu_rating", "kitsu_airing", "kitsu_season", "kitsu_movie",
        ), [])
        supplemental["jikan_airing"] = airing
        collection = Mock(update_one=Mock(return_value=SimpleNamespace(matched_count=0)))
        with (
            patch.object(builder.db, "get_collection", return_value=collection),
            patch.object(anilist, "_gql", new=AsyncMock(return_value={})),
            patch.object(builder, "fetch_supplemental_discovery_data", new=AsyncMock(return_value=supplemental)),
            patch.object(builder, "bulk_resolve_to_kitsu", new=AsyncMock(
                return_value={"mal:1": "11", "mal:2": "22", "mal:3": "33"},
            )),
            patch.object(mal, "get_anime_ranking", new=AsyncMock(return_value=[])),
            patch.object(mal, "get_seasonal_anime", new=AsyncMock(return_value=[])),
            patch("app.lib.meta_providers.bg_warm_anizip", new=AsyncMock()),
        ):
            await builder.update_discovery_catalogs_cache()
        documents = [call.args[1]["$set"] for call in collection.update_one.call_args_list]
        trending = next(doc for doc in documents if doc.get("source") == "mal" and doc["catalog_id"] == "anisync_trending")
        self.assertEqual([m["id"] for m in trending["metas"]], ["kitsu:22", "kitsu:33"])
