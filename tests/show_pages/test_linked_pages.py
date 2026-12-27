import tests  # noqa: F401  isort: skip

import asyncio
import datetime
import unittest
import urllib.parse
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import mongomock
from quart import Quart
from werkzeug.datastructures import MultiDict

import app.api.anilist as anilist_api
import app.api.jikan as jikan_api
import app.routes.meta as meta_route
from app.factory import create_app
from app.lib.starter_lineups import CATALOG_EDITOR_ROWS, build_starter_lineups
from app.routes.manifest.builder import build_user_manifest
from app.routes.manifest.catalogs import SHOW_PAGE_CATALOG_IDS, filter_user_catalogs
from app.routes.meta.stremio import map_kitsu_to_stremio
from app.routes.ui import config_form
from app.services import show_page_catalogs as spc
from app.services import stremio_catalog_push as push
from app.services.recommendations import shared_cache
from config import Config


def _media(
    al_id: int,
    *,
    mal_id: int | None = None,
    title: str = "Title",
    popularity: int = 1000,
    media_type: str = "ANIME",
    is_adult: bool | None = False,
    genres: list[str] | None = None,
    fmt: str = "TV",
) -> dict:
    m = {
        "id": al_id,
        "idMal": mal_id or (al_id + 1000),
        "type": media_type,
        "popularity": popularity,
        "episodes": 12,
        "format": fmt,
        "description": "Desc",
        "genres": genres or ["Action"],
        "tags": [],
        "status": "FINISHED",
        "averageScore": 80,
        "startDate": {"year": 2024, "month": 1, "day": 1},
        "seasonYear": 2024,
        "title": {"english": title, "romaji": title, "userPreferred": title, "native": title},
        "coverImage": {"large": f"https://img/{al_id}.jpg"},
        "bannerImage": None,
    }
    if is_adult is not None:
        m["isAdult"] = is_adult
    return m


class TestShowPageLinksManifestAndPush(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = mongomock.MongoClient().db
        self.enterContext(patch("app.services.db.db", self.db))
        self.enterContext(patch.object(Config, "PROTOCOL", "https"))
        self.enterContext(patch.object(Config, "REDIRECT_URL", "anime.test"))
        self.enterContext(patch.object(Config, "ADDON_LEGACY_HOSTS", ("legacy.test",)))

    def test_manifest_hidden_catalogs_and_resources(self):
        user_on = {"uid": "u1", "enable_catalogs": False, "enable_search": False, "show_page_links": True}
        manifest_on = build_user_manifest("u1", user_on)
        cat_ids = [c["id"] for c in manifest_on["catalogs"]]
        self.assertEqual(
            cat_ids,
            ["anisync_genre", "anisync_studio", "anisync_person", "anisync_similar", "anisync_similar"],
        )
        self.assertIn("catalog", manifest_on["resources"])
        self.assertIn("meta", manifest_on["resources"])
        sim_cats = [c for c in manifest_on["catalogs"] if c["id"] == "anisync_similar"]
        self.assertEqual([c["type"] for c in sim_cats], ["series", "movie"])
        for c in sim_cats:
            self.assertEqual(c["idPrefixes"], ["kitsu:", "mal:", "anilist:"])

        # The links are always on: an "off" value saved by the old switch is ignored.
        manifest_off = build_user_manifest(
            "u1", {**user_on, "show_page_links": False, "tracking_events_enabled": False}
        )
        self.assertEqual([c["id"] for c in manifest_off["catalogs"]], cat_ids)
        self.assertEqual(manifest_off["resources"], ["subtitles", "catalog", "meta"])

        # Never in saved orders, starter lineups, or configure editor rows
        editor_ids = {row[0] for row in CATALOG_EDITOR_ROWS}
        self.assertTrue(editor_ids.isdisjoint(SHOW_PAGE_CATALOG_IDS))
        starter = build_starter_lineups(user_on, kitsu_connected=False, kitsu_expired=False)
        for preset in starter.get("presets") or []:
            self.assertTrue(set(preset.get("catalogs") or []).isdisjoint(SHOW_PAGE_CATALOG_IDS))

    async def test_catalog_push_includes_hidden_and_upgrades_subtitles_only_resources(self):
        user = {"uid": "u_push", "manifest_token": "tok_p", "enable_catalogs": False, "enable_search": False, "show_page_links": True}
        grant = {"_id": "u_push", "link_id": "l1", "auth_key": "k1", "push_request": "req1"}
        catalogs = filter_user_catalogs(user)
        self.assertEqual(len(catalogs), 5)

        installed = {
            "manifest": {"id": "com.anisync.stremio", "resources": ["subtitles"], "catalogs": []},
            "transportUrl": "https://anime.test/tok_p/manifest.json",
        }
        from app.api.stremio import AddonCollection

        with (
            patch.object(push.stremio, "addon_collection_get", AsyncMock(side_effect=[
                AddonCollection([installed], 1), AddonCollection([dict(installed)], 1),
            ])),
            patch.object(push.stremio, "addon_collection_set", AsyncMock()) as write,
            patch.object(push, "grants") as gcol,
        ):
            gcol.return_value.find_one.return_value = {"_id": "u_push"}
            outcome, _ = await push._push(grant, user, catalogs)
        self.assertEqual(outcome, "pushed")
        pushed_manifest = write.await_args.args[1][0]["manifest"]
        self.assertEqual(pushed_manifest["resources"], ["subtitles", "catalog", "meta"])
        self.assertEqual([c["id"] for c in pushed_manifest["catalogs"]], [c["id"] for c in catalogs])

        # Already matching catalogs but missing 'catalog'/'meta' resources -> still written
        installed_matching_cats = {
            "manifest": {"id": "com.anisync.stremio", "resources": ["subtitles", {"name": "player"}], "catalogs": catalogs},
            "transportUrl": "https://anime.test/tok_p/manifest.json",
        }
        with (
            patch.object(push.stremio, "addon_collection_get", AsyncMock(side_effect=[
                AddonCollection([installed_matching_cats], 1), AddonCollection([dict(installed_matching_cats)], 1),
            ])),
            patch.object(push.stremio, "addon_collection_set", AsyncMock()) as write2,
            patch.object(push, "grants") as gcol2,
        ):
            gcol2.return_value.find_one.return_value = {"_id": "u_push"}
            outcome2, _ = await push._push(grant, user, catalogs)
        self.assertEqual(outcome2, "pushed")
        self.assertEqual(
            write2.await_args.args[1][0]["manifest"]["resources"],
            ["subtitles", "catalog", "meta", {"name": "player"}],
        )

        # A saved "off" value from the old switch is ignored
        off_cats = filter_user_catalogs({**user, "show_page_links": False})
        self.assertEqual(off_cats, catalogs)

    async def test_show_page_links_is_no_longer_a_setting(self):
        self.assertNotIn("show_page_links", config_form._PREFERENCE_FIELDS)
        self.assertNotIn("show_page_links", config_form._MANIFEST_CATALOG_FIELDS)

        user = {"uid": "u_set", "manifest_token": "tok_set", "allow_legacy_uid": False}
        with (
            patch.object(config_form, "_save_preferences", side_effect=lambda _o, d, *_a: (d, 200)),
            patch("app.services.stremio_catalog_push.request_push") as req_push,
        ):
            await config_form.handle_configure_form(user, MultiDict({"show_page_links": "false"}))
        self.assertNotIn("show_page_links", user)
        req_push.assert_not_called()


class TestShowPageCatalogRoutes(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = mongomock.MongoClient().db
        self.app = create_app()
        self.enterContext(patch("app.services.db.db", self.db))
        self.enterContext(patch("app.lib.id_resolver.resolvers.db", self.db))
        self.enterContext(patch("app.lib.id_resolver.resolvers.id_cache_collection", self.db.id_cache))
        self.enterContext(patch.object(shared_cache, "quota", self.db.anime_rec_quota))

    def _seed_fribb(self, count: int = 120):
        docs = [{"kitsu_id": i, "anilist_id": str(i), "mal_id": str(i + 1000)} for i in range(1, count + 1)]
        self.db.fribb_mappings.insert_many(docs)

    async def test_genre_studio_person_paging_and_filtering(self):
        self._seed_fribb(130)
        user = {"uid": "u_cat", "show_page_links": True, "hide_nsfw": True, "excluded_genres": ["Ecchi"]}
        access = SimpleNamespace(user=user, legacy=False, notice_only=False, has_notice=False)

        # Genre: 60 items where 55 are Ecchi (filtered out) -> 5 survive; skip=5 returns empty
        raw_genre = [
            _media(i, title=f"Show {i}", genres=["Action", "Ecchi"] if i <= 55 else ["Action"])
            for i in range(1, 61)
        ]
        # Plus one unmapped item (id 9999 not in fribb)
        raw_genre.append(_media(9999, mal_id=9999, title="Unmapped"))

        async def fake_gql(token, query, variables=None, timeout=None):
            self.assertIsNone(token)
            self.assertIsNotNone(anilist_api.recommendation_attempt_budget.get())
            page = (variables or {}).get("page", 1)
            if page == 1:
                return {"data": {"Page": {"pageInfo": {"hasNextPage": True}, "media": raw_genre[:50]}}}
            return {"data": {"Page": {"pageInfo": {"hasNextPage": False}, "media": raw_genre[50:]}}}

        with (
            patch("app.routes.catalog.resolve_install", return_value=access),
            patch("app.routes.catalog.is_valid_user_id", return_value=True),
            patch.object(anilist_api, "_gql", side_effect=fake_gql),
            patch("app.routes.catalog.formatting.format_catalog_metas_async", side_effect=lambda metas, *_a: metas),
            patch("app.services.show_page_catalogs.format_catalog_metas_async", side_effect=lambda metas, *_a: metas),
        ):
            r1 = await self.app.test_client().get("/tok/catalog/anime/anisync_genre/genre=Action.json")
            b1 = await r1.get_json()
            self.assertEqual([m["kitsu_id"] for m in b1["metas"]], ["56", "57", "58", "59", "60"])
            self.assertIn("max-age=21600", r1.headers.get("Cache-Control", ""))

            # Second page with skip=5 -> empty
            r2 = await self.app.test_client().get("/tok/catalog/anime/anisync_genre/genre=Action&skip=5.json")
            self.assertEqual((await r2.get_json())["metas"], [])

            # Unknown genre -> empty without hitting AniList
            r_bad_genre = await self.app.test_client().get("/tok/catalog/anime/anisync_genre/genre=MadeUpGenre.json")
            self.assertEqual((await r_bad_genre.get_json())["metas"], [])

            # A saved "off" value from the old switch is ignored
            user["show_page_links"] = False
            r_off = await self.app.test_client().get("/tok/catalog/anime/anisync_genre/genre=Action.json")
            self.assertEqual(len((await r_off.get_json())["metas"]), 5)
            user["show_page_links"] = True

    async def test_studio_pagination_beyond_25_and_anilist_person_merge(self):
        self._seed_fribb(80)
        user = {"uid": "u_sp", "show_page_links": True, "hide_nsfw": True}
        access = SimpleNamespace(user=user, legacy=False, notice_only=False, has_notice=False)

        async def studio_gql(_t, _q, variables=None, **_kw):
            page = variables["page"]
            start = (page - 1) * 25 + 1
            nodes = [_media(i, title=f"Studio {i}") for i in range(start, start + 25)]
            return {"data": {"Studio": {"media": {"pageInfo": {"hasNextPage": page < 2}, "nodes": nodes}}}}

        with (
            patch("app.routes.catalog.resolve_install", return_value=access),
            patch("app.routes.catalog.is_valid_user_id", return_value=True),
            patch.object(anilist_api, "_gql", side_effect=studio_gql),
            patch("app.services.show_page_catalogs.format_catalog_metas_async", side_effect=lambda metas, *_a: metas),
        ):
            r = await self.app.test_client().get("/tok/catalog/anime/anisync_studio/studio=al:14.json")
            b = await r.get_json()
            self.assertEqual(len(b["metas"]), 50)

        # AniList person: overlapping characterMedia & staffMedia with interleaved popularity + manga filter
        async def person_gql(_t, _q, variables=None, **_kw):
            return {
                "data": {
                    "Staff": {
                        "characterMedia": {
                            "pageInfo": {"hasNextPage": False},
                            "nodes": [
                                _media(1, title="Char Low", popularity=100),
                                _media(2, title="Overlap", popularity=500),
                                _media(3, title="Char High", popularity=900),
                                _media(4, title="Manga", popularity=9999, media_type="MANGA"),
                            ],
                        },
                        "staffMedia": {
                            "pageInfo": {"hasNextPage": False},
                            "nodes": [
                                _media(2, title="Overlap", popularity=500),
                                _media(5, title="Staff Mid", popularity=700),
                            ],
                        },
                    }
                }
            }

        with (
            patch("app.routes.catalog.resolve_install", return_value=access),
            patch("app.routes.catalog.is_valid_user_id", return_value=True),
            patch.object(anilist_api, "_gql", side_effect=person_gql),
            patch("app.services.show_page_catalogs.format_catalog_metas_async", side_effect=lambda metas, *_a: metas),
        ):
            rp = await self.app.test_client().get("/tok/catalog/anime/anisync_person/person=al:501.json")
            ids = [m["kitsu_id"] for m in (await rp.get_json())["metas"]]
            self.assertEqual(ids, ["3", "5", "2", "1"])

    async def test_mal_person_two_batches_preserves_jikan_order_and_manga_collision(self):
        # 55 anime entries in Jikan order (mal_id 2001..2055 -> al_id 1..55 -> kitsu_id 1..55)
        self._seed_fribb(60)
        # Seed a conflicting manga-like Fribb record? Only anime mal_ids are queried from voices+anime
        user = {"uid": "u_malp", "show_page_links": True, "hide_nsfw": True}
        access = SimpleNamespace(user=user, legacy=False, notice_only=False, has_notice=False)
        jikan_person = {
            "voices": [{"anime": {"mal_id": 1000 + i}} for i in range(55, 0, -1)],  # reverse order 55..1
            "anime": [],
            "manga": [{"manga": {"mal_id": 1001}}],
        }
        batch_calls = []

        async def batch_gql(_t, _q, variables=None, **_kw):
            ids = variables["ids"]
            batch_calls.append(len(ids))
            return {"data": {"Page": {"media": [_media(i, mal_id=1000 + i, title=f"Anime {i}") for i in ids]}}}

        with (
            patch("app.routes.catalog.resolve_install", return_value=access),
            patch("app.routes.catalog.is_valid_user_id", return_value=True),
            patch.object(jikan_api, "get_person_full", AsyncMock(return_value=jikan_person)),
            patch.object(anilist_api, "_gql", side_effect=batch_gql),
            patch("app.services.show_page_catalogs.format_catalog_metas_async", side_effect=lambda metas, *_a: metas),
        ):
            r = await self.app.test_client().get("/tok/catalog/anime/anisync_person/person=mal:11.json")
            metas = (await r.get_json())["metas"]
            self.assertEqual(batch_calls, [50, 5])
            self.assertEqual(len(metas), 50)
            self.assertEqual(metas[0]["kitsu_id"], "55")
            self.assertEqual(metas[49]["kitsu_id"], "6")

    async def test_similar_and_bad_inputs(self):
        self._seed_fribb(10)
        user = {"uid": "u_sim", "show_page_links": True, "hide_nsfw": True}
        access = SimpleNamespace(user=user, legacy=False, notice_only=False, has_notice=False)

        async def sim_gql(_t, _q, variables=None, **_kw):
            return {
                "data": {
                    "Media": {
                        "recommendations": {
                            "nodes": [
                                {"mediaRecommendation": None},
                                {"mediaRecommendation": _media(2, title="Safe")},
                                {"mediaRecommendation": _media(2, title="Dup")},
                                {"mediaRecommendation": _media(3, title="Adult", is_adult=True)},
                                {"mediaRecommendation": _media(4, title="MissingAdult", is_adult=None)},
                            ]
                        }
                    }
                }
            }

        with (
            patch("app.routes.catalog.resolve_install", return_value=access),
            patch("app.routes.catalog.is_valid_user_id", return_value=True),
            patch.object(anilist_api, "_gql", side_effect=sim_gql),
            patch("app.services.show_page_catalogs.resolve", AsyncMock(return_value=(None, "1"))),
            patch("app.services.show_page_catalogs.format_catalog_metas_async", side_effect=lambda metas, *_a: metas),
        ):
            r = await self.app.test_client().get("/tok/catalog/series/anisync_similar/similar=kitsu:1.json")
            self.assertEqual([m["kitsu_id"] for m in (await r.get_json())["metas"]], ["2"])
            self.assertIn("max-age=86400", r.headers.get("Cache-Control", ""))

        # Unmapped title -> empty
        with (
            patch("app.routes.catalog.resolve_install", return_value=access),
            patch("app.routes.catalog.is_valid_user_id", return_value=True),
            patch("app.services.show_page_catalogs.resolve", AsyncMock(return_value=(None, None))),
        ):
            r_unmapped = await self.app.test_client().get("/tok/catalog/series/anisync_similar/similar=kitsu:9999.json")
            self.assertEqual((await r_unmapped.get_json())["metas"], [])

        # Quota deferral not cached
        with (
            patch("app.routes.catalog.resolve_install", return_value=access),
            patch("app.routes.catalog.is_valid_user_id", return_value=True),
            patch.object(anilist_api, "_gql", AsyncMock(side_effect=anilist_api.AnilistRecommendationDeferred("q"))),
        ):
            r_def = await self.app.test_client().get("/tok/catalog/series/anisync_similar/similar=anilist:5.json")
            self.assertEqual((await r_def.get_json())["metas"], [])
            self.assertIn("max-age=30", r_def.headers.get("Cache-Control", ""))
            self.assertNotIn("stale-while-revalidate", r_def.headers.get("Cache-Control", ""))
            self.assertIsNone(self.db.show_page_catalog_cache.find_one({"key": "similar:anilist:5"}))

        # Bad input values -> empty
        with (
            patch("app.routes.catalog.resolve_install", return_value=access),
            patch("app.routes.catalog.is_valid_user_id", return_value=True),
        ):
            for path in (
                "/tok/catalog/anime/anisync_studio/studio=bad.json",
                "/tok/catalog/anime/anisync_person/person=kitsu:1.json",
                "/tok/catalog/series/anisync_similar/similar=tt1234.json",
            ):
                resp = await self.app.test_client().get(path)
                self.assertEqual(resp.status_code, 200)
                self.assertEqual((await resp.get_json())["metas"], [])


class TestShowPageLinksGeneration(unittest.IsolatedAsyncioTestCase):
    def test_links_on_vs_off_genres_studios_people_and_similar(self):
        kitsu = {
            "data": {
                "id": "42",
                "type": "anime",
                "attributes": {"canonicalTitle": "Bebop", "subtype": "tv", "episodeCount": 1},
            }
        }
        details = {
            "genres": ["Action"],
            "studios": [{"id": 14, "name": "Sunrise"}],
            "staff": [{"id": 501, "name": "Watanabe", "role": "Director"}],
            "characters": [{"character": "Spike", "va_id": "al:201", "va_name": "Yamadera", "va_image": "https://img/1.jpg"}],
        }
        transport = "https://anime.test/tok/manifest.json"
        enc = urllib.parse.quote(transport, safe="")

        m_on = map_kitsu_to_stremio(
            kitsu,
            "kitsu:42",
            show_details=details,
            cast_source="anilist",
            show_page_links=True,
            transport_url=transport,
        )
        urls = {(l["category"], l["name"]): l["url"] for l in m_on["links"]}
        self.assertNotIn(("Genres", "Anime"), urls)
        self.assertEqual(urls[("Genres", "Action")], f"stremio:///discover/{enc}/anime/anisync_genre?genre=Action")
        self.assertEqual(urls[("Studios", "Sunrise")], f"stremio:///discover/{enc}/anime/anisync_studio?genre=al-14")
        self.assertEqual(urls[("Directors", "Watanabe")], f"stremio:///discover/{enc}/anime/anisync_person?genre=al-501")
        self.assertEqual(urls[("Cast", "Yamadera")], f"stremio:///discover/{enc}/anime/anisync_person?genre=al-201")
        self.assertEqual(urls[("Similar", "More like this")], f"stremio:///discover/{enc}/series/anisync_similar?similar=kitsu:42")

        # Cinemeta fallback genres: only AniList genre gets a link, unknown stays in genres
        m_cm_genres = map_kitsu_to_stremio(
            kitsu,
            "kitsu:42",
            cinemeta_data={"genres": ["Action", "Animation"], "links": [{"name": "Bob", "category": "Cast", "url": "stremio:///search?search=Bob"}]},
            cast_source="cinemeta",
            show_page_links=True,
            transport_url=transport,
        )
        self.assertEqual(m_cm_genres["genres"], ["Anime", "Action", "Animation"])
        genre_links = [l["name"] for l in m_cm_genres["links"] if l["category"] == "Genres"]
        self.assertEqual(genre_links, ["Action"])
        self.assertEqual(
            [l["url"] for l in m_cm_genres["links"] if l["category"] == "Cast"],
            ["stremio:///search?search=Bob"],
        )

        # Kitsu people keep search links even when show_page_links is True
        m_kitsu = map_kitsu_to_stremio(
            kitsu,
            "kitsu:42",
            cast_source="kitsu",
            cast_items=[{"character": "Spike", "va_id": None, "va_name": "Kitsu VA", "va_image": None}],
            show_page_links=True,
            transport_url=transport,
        )
        self.assertEqual(
            [l["url"] for l in m_kitsu["links"] if l["category"] == "Cast"],
            ["stremio:///search?search=Kitsu%20VA"],
        )

        # Links off: only search links remain
        m_off = map_kitsu_to_stremio(
            kitsu,
            "kitsu:42",
            show_details=details,
            cast_source="anilist",
            show_page_links=False,
            transport_url=transport,
        )
        self.assertTrue(all(l["url"].startswith("stremio:///search?") for l in m_off["links"]))

    async def test_legacy_host_and_simkl_id_through_route(self):
        app = create_app()
        db = mongomock.MongoClient().db
        db.fribb_mappings.insert_one({"kitsu_id": 42, "anilist_id": "1", "mal_id": "1"})
        db.fribb_mappings.insert_one({"kitsu_id": 2, "anilist_id": "2", "mal_id": "1002"})
        user = {"uid": "u_leg", "manifest_token": "cur_tok", "show_page_links": True, "cast_source": "off"}
        access = SimpleNamespace(user=user, legacy=True, notice_only=False, has_notice=True)
        kitsu = {"data": {"id": "42", "type": "anime", "attributes": {"canonicalTitle": "Show", "subtype": "tv", "episodeCount": 1}}}

        with ExitStack() as stack:
            stack.enter_context(patch.object(Config, "PROTOCOL", "https"))
            stack.enter_context(patch.object(Config, "REDIRECT_URL", "anime.test"))
            stack.enter_context(patch.object(Config, "ADDON_LEGACY_HOSTS", ("legacy.test",)))
            stack.enter_context(patch("app.services.db.db", db))
            stack.enter_context(patch("app.lib.id_resolver.resolvers.db", db))
            stack.enter_context(patch("app.lib.id_resolver.resolvers.id_cache_collection", db.id_cache))
            stack.enter_context(patch.object(shared_cache, "quota", db.anime_rec_quota))
            stack.enter_context(patch.object(meta_route, "resolve_install", return_value=access))
            stack.enter_context(patch.object(meta_route, "is_valid_user_id", return_value=True))
            stack.enter_context(patch.object(meta_route, "resolve_simkl_to_kitsu", AsyncMock(return_value="42")))
            stack.enter_context(patch.object(meta_route, "resolve", AsyncMock(return_value=("1", "1"))))
            stack.enter_context(patch.object(meta_route, "fetch_kitsu_meta", AsyncMock(return_value=kitsu)))
            stack.enter_context(patch.object(meta_route, "fetch_anizp_metadata", AsyncMock(return_value={})))
            stack.enter_context(patch.object(meta_route, "fetch_provider_overrides", AsyncMock(return_value=(None, None))))
            stack.enter_context(patch.object(meta_route, "get_show_details", AsyncMock(return_value={"genres": [], "studios": [], "staff": [], "characters": []})))
            stack.enter_context(patch("app.routes.catalog.resolve_install", return_value=access))
            stack.enter_context(patch("app.routes.catalog.is_valid_user_id", return_value=True))
            stack.enter_context(patch("app.services.show_page_catalogs.resolve", AsyncMock(return_value=("1", "1"))))
            stack.enter_context(patch("app.services.show_page_catalogs.format_catalog_metas_async", side_effect=lambda metas, *_a: metas))
            stack.enter_context(
                patch.object(
                    anilist_api,
                    "_gql",
                    AsyncMock(return_value={"data": {"Media": {"recommendations": {"nodes": [{"mediaRecommendation": _media(2, title="Rec 2")}]}}}}),
                )
            )

            # Legacy host + legacy key
            r_leg = await app.test_client().get("/legacy_key/meta/series/simkl:999.json", headers={"Host": "legacy.test"})
            links_leg = (await r_leg.get_json())["meta"]["links"]
            sim_link = next(l for l in links_leg if l["category"] == "Similar")
            expected_enc = urllib.parse.quote("https://legacy.test/legacy_key/manifest.json", safe="")
            self.assertEqual(sim_link["url"], f"stremio:///discover/{expected_enc}/series/anisync_similar?similar=kitsu:42")

            # Follow the similar link through the real catalog route
            path_part = sim_link["url"].split(f"/{expected_enc}", 1)[1]
            cat_path, _, cat_qs = path_part.partition("?")
            r_sim = await app.test_client().get(f"/legacy_key/catalog{cat_path}/{cat_qs}.json")
            self.assertEqual([m["kitsu_id"] for m in (await r_sim.get_json())["metas"]], ["2"])

            # Unknown host falls back to the canonical host with the segment the request used,
            # never the current install token (a legacy uid request must not reveal it)
            r_unk = await app.test_client().get("/legacy_key/meta/series/simkl:999.json", headers={"Host": "evil.test"})
            sim_unk = next(l for l in (await r_unk.get_json())["meta"]["links"] if l["category"] == "Similar")
            fallback_enc = urllib.parse.quote("https://anime.test/legacy_key/manifest.json", safe="")
            self.assertIn(fallback_enc, sim_unk["url"])
            self.assertNotIn("cur_tok", sim_unk["url"])


class TestLinkedPageTimeouts(unittest.IsolatedAsyncioTestCase):
    async def test_failed_fetch_returns_short_cache_control(self):
        from app.services import show_page_catalogs as spc

        app = Quart(__name__)
        spc._inflight_fetches.clear()
        with (
            patch.object(spc, "_read_raw_cache", return_value=None),
            patch.object(spc, "_fetch_genre_raw", AsyncMock(return_value=([], False, True))),
        ):
            async with app.test_request_context("/u1/catalog/anime/anisync_genre/genre=Action.json"):
                resp = await spc.handle_show_page_catalog(
                    {"uid": "u1"}, "u1", "anime", "anisync_genre", {"genre": "Action"},
                )
        self.assertEqual(await resp.get_json(), {"metas": []})
        cc = resp.headers.get("Cache-Control", "")
        self.assertIn("max-age=30", cc)
        self.assertNotIn("stale-while-revalidate", cc)

    async def test_slow_cold_fetch_times_out_and_caches_in_background(self):
        from app.services import show_page_catalogs as spc

        app = Quart(__name__)
        spc._inflight_fetches.clear()
        release = asyncio.Event()
        written = {}
        fetch_calls = 0

        async def slow_fetch(_studio_id):
            nonlocal fetch_calls
            fetch_calls += 1
            await release.wait()
            return ([{"id": 99, "type": "ANIME", "isAdult": False}], False, False)

        with (
            patch.object(spc, "_REQUEST_WAIT_SECONDS", 0.05),
            patch.object(spc, "_read_raw_cache", return_value=None),
            patch.object(spc, "_write_raw_cache", side_effect=lambda k, v: written.__setitem__(k, v)),
            patch.object(spc, "_fetch_studio_raw", side_effect=slow_fetch),
        ):
            async with app.test_request_context("/u1/catalog/anime/anisync_studio/studio=al:5.json"):
                resp1 = await spc.handle_show_page_catalog(
                    {"uid": "u1"}, "u1", "anime", "anisync_studio", {"studio": "al:5"},
                )
                resp2 = await spc.handle_show_page_catalog(
                    {"uid": "u1"}, "u1", "anime", "anisync_studio", {"studio": "al:5"},
                )
            self.assertEqual(await resp1.get_json(), {"metas": []})
            self.assertEqual(await resp2.get_json(), {"metas": []})
            self.assertIn("max-age=30", resp1.headers.get("Cache-Control", ""))
            self.assertEqual(fetch_calls, 1)

            release.set()
            await asyncio.sleep(0.05)

        self.assertIn("studio:al:5", written)
        self.assertEqual(len(written["studio:al:5"]), 1)


class TestShowPageWarmAndTimeouts(unittest.IsolatedAsyncioTestCase):
    def test_wait_timeout_raises_for_person_and_studio_only(self):
        self.assertEqual(spc._wait_timeout("anisync_person"), 5.0)
        self.assertEqual(spc._wait_timeout("anisync_studio"), 5.0)
        self.assertEqual(spc._wait_timeout("anisync_genre"), 2.8)
        self.assertEqual(spc._wait_timeout("anisync_similar"), 2.8)
        with patch.object(spc, "_REQUEST_WAIT_SECONDS", 0.05):
            self.assertEqual(spc._wait_timeout("anisync_studio"), 0.05)

    async def test_warm_genre_catalogs_skips_fresh_and_stops_on_quota(self):
        client = mongomock.MongoClient()
        db = client["anisync_test"]
        now = spc._now_naive_utc()
        col = db.get_collection(spc._CACHE_COLLECTION)
        col.insert_one({"key": "genre:Action", "items": [{"id": 1}], "expires_at": now + datetime.timedelta(hours=20)})
        col.insert_one({"key": "genre:Comedy", "items": [{"id": 2}], "expires_at": now + datetime.timedelta(minutes=30)})

        fetched = []

        async def fake_fetch(genre: str):
            fetched.append(genre)
            if genre == "Drama":
                return [], True, False
            return [{"id": 10, "type": "ANIME", "isAdult": False}], False, False

        with (
            patch("app.services.db.db", db),
            patch("app.services.db.write_leases.db", db),
            patch.object(spc, "_fetch_genre_raw", side_effect=fake_fetch),
        ):
            warmed = await spc.warm_genre_catalogs_once(pause=0)

        self.assertEqual(warmed, 2)  # Adventure + Comedy; stopped at Drama
        self.assertEqual(fetched, ["Adventure", "Comedy", "Drama"])
        self.assertIsNotNone(col.find_one({"key": "genre:Adventure"}))
        self.assertEqual(col.find_one({"key": "genre:Comedy"})["items"], [{"id": 10, "type": "ANIME", "isAdult": False}])


class TestShowPageColonFreeLinks(unittest.IsolatedAsyncioTestCase):
    def test_map_kitsu_to_stremio_emits_dash_links(self):
        kitsu = {"data": {"id": "42", "type": "anime", "attributes": {"canonicalTitle": "Bebop", "subtype": "tv", "episodeCount": 1}}}
        details = {
            "genres": ["Action"],
            "studios": [{"id": 14, "name": "Sunrise"}],
            "staff": [{"id": 501, "name": "Watanabe", "role": "Director"}],
            "characters": [{"character": "Spike", "va_id": "al:201", "va_name": "Yamadera", "va_image": None}],
        }
        mal_cast = [{"character": "Spike", "va_id": "mal:11", "va_name": "Mal VA", "va_image": None}]
        transport = "https://anime.test/tok/manifest.json"
        enc = urllib.parse.quote(transport, safe="")

        m_al = map_kitsu_to_stremio(kitsu, "kitsu:42", show_details=details, cast_source="anilist", show_page_links=True, transport_url=transport)
        urls = {(item["category"], item["name"]): item["url"] for item in m_al["links"]}
        self.assertEqual(urls[("Studios", "Sunrise")], f"stremio:///discover/{enc}/anime/anisync_studio?genre=al-14")
        self.assertEqual(urls[("Directors", "Watanabe")], f"stremio:///discover/{enc}/anime/anisync_person?genre=al-501")
        self.assertEqual(urls[("Cast", "Yamadera")], f"stremio:///discover/{enc}/anime/anisync_person?genre=al-201")

        m_mal = map_kitsu_to_stremio(kitsu, "kitsu:42", show_details=details, cast_source="mal", cast_items=mal_cast, show_page_links=True, transport_url=transport)
        mal_urls = {(item["category"], item["name"]): item["url"] for item in m_mal["links"]}
        self.assertEqual(mal_urls[("Cast", "Mal VA")], f"stremio:///discover/{enc}/anime/anisync_person?genre=mal-11")

    def test_manifest_person_and_studio_declare_genre_slot(self):
        from app.routes.manifest.catalogs import SHOW_PAGE_CATALOGS, filter_user_catalogs

        for source in (SHOW_PAGE_CATALOGS, filter_user_catalogs({"uid": "u1", "enable_catalogs": False})):
            by_id = {c["id"]: c for c in source if c["id"] in ("anisync_genre", "anisync_studio", "anisync_person")}
            self.assertEqual(set(by_id), {"anisync_genre", "anisync_studio", "anisync_person"})
            for cid in ("anisync_studio", "anisync_person"):
                cat = by_id[cid]
                self.assertEqual(cat["extra"], [{"name": "genre", "isRequired": True}, {"name": "skip"}])
                self.assertEqual(cat["extraSupported"], ["genre", "skip"])
                self.assertEqual(cat["extraRequired"], ["genre"])
                self.assertNotIn("options", cat["extra"][0])

    async def test_handler_accepts_colon_and_dash_and_shares_cache_key(self):
        app = Quart(__name__)
        sample = [{"id": 99, "type": "ANIME", "isAdult": False}]
        studio_calls = []
        al_person_calls = []
        mal_person_calls = []
        cache_store = {}

        async def fake_studio(sid):
            studio_calls.append(sid)
            return sample, False, False

        async def fake_al_person(pid):
            al_person_calls.append(pid)
            return sample, False, False

        async def fake_mal_person(pid):
            mal_person_calls.append(pid)
            return sample, False, False

        with (
            patch.object(spc, "_read_raw_cache", side_effect=lambda k: cache_store.get(k)),
            patch.object(spc, "_write_raw_cache", side_effect=lambda k, v: cache_store.__setitem__(k, v)),
            patch.object(spc, "_fetch_studio_raw", side_effect=fake_studio),
            patch.object(spc, "_fetch_anilist_person_raw", side_effect=fake_al_person),
            patch.object(spc, "_fetch_mal_person_raw", side_effect=fake_mal_person),
            patch.object(spc, "_anilist_media_to_metas", AsyncMock(return_value=[{"id": "kitsu:1", "kitsu_id": "1", "name": "Test"}])),
            patch.object(spc, "apply_catalog_dub_filter", AsyncMock(side_effect=lambda m, *_: m)),
            patch.object(spc, "apply_content_filters", AsyncMock(side_effect=lambda m, *_, **__: m)),
            patch.object(spc, "format_catalog_metas_async", AsyncMock(side_effect=lambda m, *_: m)),
        ):
            async with app.test_request_context("/u1/catalog/anime/anisync_studio.json"):
                r0 = await spc.handle_show_page_catalog({"uid": "u1"}, "u1", "anime", "anisync_studio", {"genre": "al-14"})
                r1 = await spc.handle_show_page_catalog({"uid": "u1"}, "u1", "anime", "anisync_studio", {"studio": "al-14"})
                r2 = await spc.handle_show_page_catalog({"uid": "u1"}, "u1", "anime", "anisync_studio", {"studio": "al:14"})
                self.assertEqual(len((await r0.get_json())["metas"]), 1)
                self.assertEqual(len((await r1.get_json())["metas"]), 1)
                self.assertEqual(len((await r2.get_json())["metas"]), 1)
                self.assertEqual(studio_calls, [14])
                self.assertIn("studio:al:14", cache_store)

                r3g = await spc.handle_show_page_catalog({"uid": "u1"}, "u1", "anime", "anisync_person", {"genre": "al-501"})
                r3 = await spc.handle_show_page_catalog({"uid": "u1"}, "u1", "anime", "anisync_person", {"person": "al-501"})
                r4 = await spc.handle_show_page_catalog({"uid": "u1"}, "u1", "anime", "anisync_person", {"person": "al:501"})
                self.assertEqual(len((await r3g.get_json())["metas"]), 1)
                self.assertEqual(len((await r3.get_json())["metas"]), 1)
                self.assertEqual(len((await r4.get_json())["metas"]), 1)
                self.assertEqual(al_person_calls, [501])
                self.assertIn("person:al:501", cache_store)

                r5g = await spc.handle_show_page_catalog({"uid": "u1"}, "u1", "anime", "anisync_person", {"genre": "mal-7"})
                r5 = await spc.handle_show_page_catalog({"uid": "u1"}, "u1", "anime", "anisync_person", {"person": "mal-7"})
                r6 = await spc.handle_show_page_catalog({"uid": "u1"}, "u1", "anime", "anisync_person", {"person": "mal:7"})
                self.assertEqual(len((await r5g.get_json())["metas"]), 1)
                self.assertEqual(len((await r5.get_json())["metas"]), 1)
                self.assertEqual(len((await r6.get_json())["metas"]), 1)
                self.assertEqual(mal_person_calls, [7])
                self.assertIn("person:mal:7", cache_store)

                for bad_id, bad_filters in [
                    ("anisync_studio", {"genre": "Comedy"}),
                    ("anisync_studio", {"studio": "al_14"}),
                    ("anisync_person", {"genre": "Comedy"}),
                    ("anisync_person", {"person": "al_1"}),
                    ("anisync_person", {"person": "junk"}),
                ]:
                    bad = await spc.handle_show_page_catalog({"uid": "u1"}, "u1", "anime", bad_id, bad_filters)
                    self.assertEqual(bad.status_code, 200)
                    self.assertEqual(await bad.get_json(), {"metas": []})

            # Query-param form (?genre= and legacy ?person= / ?studio=) works identically.
            for q_path, cid in [
                ("/u1/catalog/anime/anisync_studio.json?genre=al-14", "anisync_studio"),
                ("/u1/catalog/anime/anisync_studio.json?studio=al-14", "anisync_studio"),
                ("/u1/catalog/anime/anisync_person.json?genre=al-501", "anisync_person"),
                ("/u1/catalog/anime/anisync_person.json?person=al-501", "anisync_person"),
            ]:
                async with app.test_request_context(q_path):
                    qr = await spc.handle_show_page_catalog({"uid": "u1"}, "u1", "anime", cid, {})
                    self.assertEqual(len((await qr.get_json())["metas"]), 1)

    async def test_catalog_routes_accept_genre_and_legacy_extras(self):
        from types import SimpleNamespace

        from app.factory import create_app

        db = mongomock.MongoClient()["anisync_test_routes"]
        real_app = create_app()
        access = SimpleNamespace(user={"uid": "u1", "hide_nsfw": True}, legacy=False, notice_only=False, has_notice=False)
        sample = [{"id": 99, "type": "ANIME", "isAdult": False}]
        cache_store = {}

        with (
            patch("app.services.db.db", db),
            patch("app.routes.catalog.resolve_install", return_value=access),
            patch("app.routes.catalog.is_valid_user_id", return_value=True),
            patch.object(spc, "_read_raw_cache", side_effect=lambda k: cache_store.get(k)),
            patch.object(spc, "_write_raw_cache", side_effect=lambda k, v: cache_store.__setitem__(k, v)),
            patch.object(spc, "_fetch_studio_raw", AsyncMock(return_value=(sample, False, False))),
            patch.object(spc, "_fetch_anilist_person_raw", AsyncMock(return_value=(sample, False, False))),
            patch.object(spc, "_anilist_media_to_metas", AsyncMock(return_value=[{"id": "kitsu:1", "kitsu_id": "1", "name": "Test"}])),
            patch.object(spc, "apply_catalog_dub_filter", AsyncMock(side_effect=lambda m, *_: m)),
            patch.object(spc, "apply_content_filters", AsyncMock(side_effect=lambda m, *_, **__: m)),
            patch.object(spc, "format_catalog_metas_async", AsyncMock(side_effect=lambda m, *_: m)),
        ):
            client = real_app.test_client()
            for path in (
                "/tok/catalog/anime/anisync_studio/genre=al-14.json",
                "/tok/catalog/anime/anisync_studio.json?genre=al-14",
                "/tok/catalog/anime/anisync_studio/studio=al-14.json",
                "/tok/catalog/anime/anisync_person/genre=al-501.json",
                "/tok/catalog/anime/anisync_person.json?genre=al-501",
                "/tok/catalog/anime/anisync_person/person=al-501.json",
            ):
                resp = await client.get(path)
                self.assertEqual(resp.status_code, 200, path)
                self.assertEqual(len((await resp.get_json())["metas"]), 1, path)

            empty = await client.get("/tok/catalog/anime/anisync_person/genre=Comedy.json")
            self.assertEqual(empty.status_code, 200)
            self.assertEqual(await empty.get_json(), {"metas": []})
