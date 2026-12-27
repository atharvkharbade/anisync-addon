import tests  # noqa: F401  isort: skip

import datetime
import json
import os
import sys
import types
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import httpx

sys.modules.setdefault("google_play_scraper", types.ModuleType("google_play_scraper"))

from quart import Quart

from app.api import jikan as jikan_api
from app.api import stremio
from app.routes.manifest.builder import MANIFEST
from app.routes import meta as meta_routes
from app.routes.catalog.formatting import format_catalog_metas
from app.routes.ui import config_form
from app.services import playback_events, show_page_catalogs, stremio_catalog_push, stremio_renewal, watched_push
from app.services.recommendations import filters as rec_filters
from app.services.recommendations.pipeline import theme_rows
from config import Config


class TestV160StressFixesRound4(unittest.IsolatedAsyncioTestCase):
    def test_a1_catalog_settings_revert_to_default_while_omitted_keep_saved(self):
        user = {
            "uid": "2000002",
            "anilist_token": "tok",
            "catalogs": ["anisync_trending", "mal_watching"],
            "catalogs_order": ["anisync_trending", "mal_watching"],
            "catalog_configs": {
                "anisync_trending": {
                    "placement": "discover_only",
                    "sort_by": "score",
                    "sort_order": "asc",
                    "poster_art": False,
                },
                "mal_watching": {
                    "placement": "discover_only",
                    "sort_by": "title",
                    "sort_order": "asc",
                    "poster_art": False,
                },
            },
        }
        # Posted {} for anisync_trending resets placement, sort_by, sort_order, poster_art;
        # mal_watching is omitted from posted and must retain its saved config.
        form = {
            "sorted_catalogs": "anisync_trending",
            "cat_anisync_trending": "on",
            "catalog_configs": json.dumps({"anisync_trending": {}}),
        }
        changes = config_form._catalog_form_changes(user, form, edit_kitsu=False)
        trending_cfg = changes["catalog_configs"]["anisync_trending"]
        self.assertNotIn("placement", trending_cfg)
        self.assertNotIn("sort_by", trending_cfg)
        self.assertNotIn("sort_order", trending_cfg)
        self.assertNotIn("poster_art", trending_cfg)
        self.assertEqual(
            changes["catalog_configs"]["mal_watching"],
            {"placement": "discover_only", "sort_by": "title", "sort_order": "asc", "poster_art": False},
        )

        # Explicit discover_only still saves cleanly
        form2 = {
            "sorted_catalogs": "anisync_trending",
            "cat_anisync_trending": "on",
            "catalog_configs": json.dumps({"anisync_trending": {"placement": "discover_only"}}),
        }
        changes2 = config_form._catalog_form_changes(user, form2, edit_kitsu=False)
        self.assertEqual(changes2["catalog_configs"]["anisync_trending"].get("placement"), "discover_only")

    async def test_a2_install_replaces_legacy_uid_entry_and_ignores_foreign_entries(self):
        user = {
            "uid": "2000002",
            "manifest_token": "tok-secret-123",
            "allow_legacy_uid": False,
            "catalogs": ["anisync_trending"],
            "catalogs_order": ["anisync_trending"],
        }
        grant = {"_id": "2000002", "auth_key": "k-1", "link_id": "link-1", "can_manage_addons": True}
        addons = [
            {
                "transportUrl": f"{Config.PROTOCOL}://{Config.REDIRECT_URL}/other-user/manifest.json",
                "manifest": {"id": MANIFEST["id"], "catalogs": []},
            },
            {
                "transportUrl": f"{Config.PROTOCOL}://{Config.REDIRECT_URL}/2000002/manifest.json",
                "manifest": {"id": MANIFEST["id"], "catalogs": []},
            },
        ]
        pushed = []

        async def fake_set(_key, new_addons):
            pushed.append(list(new_addons))
            addons[:] = new_addons

        fake_grant_col = MagicMock()
        with (
            patch.object(stremio_catalog_push, "exact_user", return_value=user),
            patch.object(stremio_catalog_push, "grants", return_value=fake_grant_col),
            patch.object(stremio_catalog_push, "claim_write_lease", return_value="owner-1"),
            patch.object(stremio_catalog_push, "release_write_lease"),
            patch.object(stremio_catalog_push.stremio, "addon_collection_get", AsyncMock(side_effect=lambda _: stremio.AddonCollection(list(addons), "m1"))),
            patch.object(stremio_catalog_push.stremio, "addon_collection_set", AsyncMock(side_effect=fake_set)),
        ):
            fake_grant_col.find_one.return_value = grant
            outcome = await stremio_catalog_push.install_to_collection("2000002", user, grant)

        self.assertEqual(outcome, "reinstalled")
        self.assertEqual(len(pushed), 2)
        self.assertEqual(pushed[0], pushed[1][:1])
        result_urls = [a["transportUrl"] for a in pushed[1]]
        self.assertEqual(
            result_urls,
            [
                f"{Config.PROTOCOL}://{Config.REDIRECT_URL}/other-user/manifest.json",
                f"{Config.PROTOCOL}://{Config.REDIRECT_URL}/tok-secret-123/manifest.json",
            ],
        )

    async def test_b2_stremio_renewal_distinguishes_timeout_from_rejected_signin(self):
        grant = {
            "_id": "stremio_1",
            "link_id": "l1",
            "account_id": "acc1",
            "auth_key": "old-key",
            "email": "u@example.com",
            "encrypted_password": "enc",
            "watched_consent": True,
        }
        with (
            patch.object(stremio_renewal, "decrypt_credential", return_value="pw"),
            patch.object(stremio_renewal.stremio, "login", AsyncMock(side_effect=httpx.ConnectTimeout("timeout"))),
        ):
            with self.assertRaises(stremio_renewal.RenewalUnavailable):
                await stremio_renewal.renew_stremio_session(grant)

        with (
            patch.object(stremio_renewal, "decrypt_credential", return_value="pw"),
            patch.object(stremio_renewal.stremio, "login", AsyncMock(side_effect=stremio.SignInRejected("bad"))),
        ):
            self.assertIsNone(await stremio_renewal.renew_stremio_session(grant))

        # watched_push keeps grant alive with retry=True on RenewalUnavailable, and expires on None
        async def _check_push(renewal_side_effect, expected_retry, expected_expire_calls):
            result_holder = []

            def capture_finish(_provider, _grant, _mode, res, _status):
                result_holder.append(res)

            with (
                patch.object(watched_push, "grants") as grants_fn,
                patch.object(watched_push, "renew_write_lease", return_value=True),
                patch.object(watched_push, "_sync", AsyncMock(side_effect=stremio.InvalidKey())),
                patch.object(watched_push, "_finish", side_effect=capture_finish),
                patch.object(watched_push, "expire") as expire_mock,
                patch.object(stremio_renewal, "renew_stremio_session", AsyncMock(side_effect=renewal_side_effect)),
            ):
                grants_fn.return_value.find_one.return_value = grant
                grants_fn.return_value.update_one.return_value = MagicMock(matched_count=1)
                await watched_push._run_claimed("stremio_1", "stremio", "k", "owner")
                self.assertEqual(result_holder[0].retry, expected_retry)
                self.assertEqual(expire_mock.call_count, expected_expire_calls)

        await _check_push(stremio_renewal.RenewalUnavailable("timeout"), True, 0)
        await _check_push([None], False, 1)

    async def test_b3_theme_rows_apply_shown_in_catalogs_exclusions(self):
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

    async def test_b4_jikan_person_error_marks_failed_and_404_returns_empty(self):
        with patch.object(jikan_api, "_jikan_request", AsyncMock(side_effect=jikan_api.JikanRequestError("503"))):
            items, rate_limited, failed = await show_page_catalogs._fetch_mal_person_raw(12345)
        self.assertEqual(items, [])
        self.assertFalse(rate_limited)
        self.assertTrue(failed)

        # Genuine 404 returns None -> empty, not failed
        fake_client = MagicMock()
        fake_resp = MagicMock(status_code=404)
        fake_client.get = AsyncMock(return_value=fake_resp)
        with (
            patch.object(jikan_api, "get_jikan_endpoints", return_value=["https://api.jikan.moe/v4"]),
            patch.object(jikan_api, "get_client", return_value=fake_client),
        ):
            person = await jikan_api.get_person_full(99999999, raise_on_error=True)
        self.assertIsNone(person)

    async def test_b5_meta_passes_imdb_id_to_get_poster_url(self):
        app = Quart(__name__)
        user = {
            "uid": "2000002",
            "poster_provider": "custom",
            "custom_poster_pattern": "https://img/{imdb_id}.jpg",
            "show_page_links": False,
        }
        access = types.SimpleNamespace(user=user, legacy=False, notice_only=False, has_notice=False)
        fake_kitsu = {
            "data": {
                "id": "1",
                "attributes": {
                    "canonicalTitle": "Cowboy Bebop",
                    "titles": {"en": "Cowboy Bebop"},
                    "subtype": "TV",
                    "status": "finished",
                    "posterImage": {"large": "https://kitsu/1.jpg"},
                },
            }
        }
        fake_meta = {"id": "kitsu:1", "type": "series", "name": "Cowboy Bebop", "poster": "https://kitsu/1.jpg", "videos": []}

        with (
            patch.object(meta_routes, "resolve_install", return_value=access),
            patch.object(meta_routes, "resolve", AsyncMock(return_value=("1", "1"))),
            patch.object(meta_routes, "fetch_kitsu_meta", AsyncMock(return_value=fake_kitsu)),
            patch.object(meta_routes, "fetch_anizp_metadata", AsyncMock(return_value={"mappings": {"imdb_id": "tt0213338"}})),
            patch.object(meta_routes, "resolve_external_ids", return_value=("tt0213338", None, None, False)),
            patch.object(meta_routes, "fetch_cinemeta_metadata", AsyncMock(return_value={})),
            patch.object(meta_routes, "fetch_provider_overrides", AsyncMock(return_value=(None, None))),
            patch.object(meta_routes, "get_afl_episode_types", return_value={}),
            patch.object(meta_routes, "get_episode_schedule", return_value=[]),
            patch.object(meta_routes, "get_show_details", AsyncMock(return_value={})),
            patch.object(meta_routes, "get_mal_cast", AsyncMock(return_value=[])),
            patch.object(meta_routes, "get_kitsu_cast", AsyncMock(return_value=[])),
            patch("app.services.tmdb_credits.fetch_person_ids", AsyncMock(return_value=([], True))),
            patch.object(meta_routes, "map_kitsu_to_stremio", return_value=fake_meta),
            patch.object(meta_routes, "apply_provider_overrides", return_value=(None, None)),
            patch("app.services.poster.get_poster_url", return_value="https://img/tt0213338.jpg") as poster_mock,
            patch.object(meta_routes, "build_expired_trackers_notice", return_value=""),
        ):
            async with app.test_request_context("/tok/meta/series/kitsu:1.json"):
                resp = await meta_routes.handle_meta("2000002", "series", "kitsu:1")
                payload = json.loads(await resp.get_data(as_text=True))

        self.assertEqual(payload["meta"]["poster"], "https://img/tt0213338.jpg")
        poster_mock.assert_called_once()
        self.assertEqual(poster_mock.call_args.kwargs.get("imdb_id"), "tt0213338")

    def test_b6_landscape_catalog_keeps_provider_landscape_art_and_portrait_poster(self):
        items = [{
            "id": "kitsu:1",
            "kitsu_id": "1",
            "imdb_id": "tt0213338",
            "name": "Cowboy Bebop",
            "poster": "https://media.kitsu.app/poster.jpg",
            "background": "https://media.kitsu.app/banner.jpg",
        }]
        user_shape = {
            "poster_provider": "custom",
            "custom_poster_pattern": "https://img.example/{shape}/{imdb_id}.jpg",
            "catalog_configs": {"anisync_trending": {"shape": "landscape", "poster_art": True}},
        }
        with patch("app.lib.meta_providers.enrich_catalog_metas_artwork", return_value={}):
            out = format_catalog_metas(items, user_shape, "series", "anisync_trending")
        self.assertEqual(out[0]["posterShape"], "landscape")
        self.assertEqual(out[0]["poster"], "https://img.example/landscape/tt0213338.jpg")
        self.assertEqual(out[0]["landscape_poster"], "https://img.example/landscape/tt0213338.jpg")
        self.assertEqual(out[0]["portrait_poster"], "https://img.example/poster/tt0213338.jpg")

        # Pattern without {shape}/{endpoint} must still fall back to background banner on landscape rows
        user_no_shape = {
            "poster_provider": "custom",
            "custom_poster_pattern": "https://img.example/static/{imdb_id}.jpg",
            "catalog_configs": {"anisync_trending": {"shape": "landscape", "poster_art": True}},
        }
        with patch("app.lib.meta_providers.enrich_catalog_metas_artwork", return_value={}):
            out2 = format_catalog_metas(items, user_no_shape, "series", "anisync_trending")
        self.assertEqual(out2[0]["poster"], "https://media.kitsu.app/banner.jpg")

    def test_b6_rpdb_landscape_art_only_for_tier_two_keys(self):
        items = [{
            "id": "kitsu:1", "kitsu_id": "1", "imdb_id": "tt0213338", "name": "Cowboy Bebop",
            "poster": "https://media.kitsu.app/poster.jpg", "background": "https://media.kitsu.app/banner.jpg",
        }]
        for key, expect_backdrop in (("t0-free-rpdb", False), ("t1-abc", False), ("t2-abc", True)):
            user = {
                "poster_provider": "rpdb", "rpdb_api_key": key, "rpdb_key_valid": True,
                "rpdb_key_last_checked": datetime.datetime.utcnow(),
                "catalog_configs": {"anisync_trending": {"shape": "landscape"}},
            }
            with patch("app.lib.meta_providers.enrich_catalog_metas_artwork", return_value={}):
                out = format_catalog_metas([dict(items[0])], user, "series", "anisync_trending")
            with self.subTest(key=key):
                if expect_backdrop:
                    self.assertIn("/backdrop-default/", out[0]["poster"])
                else:
                    self.assertEqual(out[0]["poster"], "https://media.kitsu.app/banner.jpg")

    def test_b6_top_posters_keeps_banner_on_landscape_rows(self):
        item = {
            "id": "kitsu:1", "kitsu_id": "1", "imdb_id": "tt0213338", "name": "Cowboy Bebop",
            "poster": "https://media.kitsu.app/poster.jpg", "background": "https://media.kitsu.app/banner.jpg",
        }
        user = {
            "poster_provider": "top_poster", "top_poster_key": "TP-abc123", "top_key_valid": True,
            "catalog_configs": {"anisync_trending": {"shape": "landscape"}},
        }
        with patch("app.lib.meta_providers.enrich_catalog_metas_artwork", return_value={}):
            out = format_catalog_metas([item], user, "series", "anisync_trending")
        self.assertEqual(out[0]["poster"], "https://media.kitsu.app/banner.jpg")

    async def test_c1_library_episodes_falls_back_to_kitsu_when_anizip_has_no_count(self):
        job = {"uid": "u1", "content_type": "series", "videos": []}
        parsed = types.SimpleNamespace(season=1)
        ids = types.SimpleNamespace(kitsu_id="100", mal_id="200", anilist_id="300", simkl_id=None)
        with (
            patch.object(playback_events, "get_user_anime_meta_status", return_value=None),
            patch("app.routes.meta.fetch_anizp_metadata", AsyncMock(return_value={})),
            patch("app.api.kitsu.get_episode_count", AsyncMock(return_value=12)) as kitsu_ep_mock,
        ):
            eps = await playback_events._library_episodes(job, ids, parsed)
        self.assertEqual(eps, [(1, 12)])
        kitsu_ep_mock.assert_awaited_once_with("100")

    async def test_whole_show_mark_on_airing_show_stops_at_newest_aired_episode(self):
        job = {"uid": "u1", "content_type": "series", "videos": []}
        parsed = types.SimpleNamespace(season=None)
        ids = types.SimpleNamespace(kitsu_id="50966", mal_id="62484", anilist_id="198727", simkl_id=None)
        with (
            patch.object(playback_events, "get_user_anime_meta_status", return_value={"total_episodes": 11}),
            patch.object(playback_events, "_aired_episode_cap", return_value=10),
        ):
            self.assertEqual(await playback_events._library_episodes(job, ids, parsed), [(1, 10)])
        with (
            patch.object(playback_events, "get_user_anime_meta_status", return_value={"total_episodes": 11}),
            patch.object(playback_events, "_aired_episode_cap", return_value=0),
        ):
            self.assertEqual(await playback_events._library_episodes(job, ids, parsed), [])
        with (
            patch.object(playback_events, "get_user_anime_meta_status", return_value={"total_episodes": 12}),
            patch.object(playback_events, "_aired_episode_cap", return_value=None),
        ):
            self.assertEqual(await playback_events._library_episodes(job, ids, parsed), [(1, 12)])

    def test_aired_episode_cap_reads_anilist_then_animeschedule(self):
        ids = types.SimpleNamespace(kitsu_id="1", mal_id="62484", anilist_id="198727", simkl_id=None)
        now = datetime.datetime.now(datetime.UTC).replace(tzinfo=None)

        def fake_db(airing, schedule):
            collections = {
                "anilist_airing_cache": MagicMock(find_one=MagicMock(return_value=airing)),
                "animeschedule_episodes": MagicMock(find=MagicMock(return_value=schedule)),
            }
            return MagicMock(get_collection=lambda name: collections[name])

        with patch("app.services.db.db", fake_db({"status": "RELEASING", "nextAiringEpisode": {"episode": 11}}, [])):
            self.assertEqual(playback_events._aired_episode_cap(ids), 10)
        with patch("app.services.db.db", fake_db({"status": "NOT_YET_RELEASED", "nextAiringEpisode": None}, [])):
            self.assertEqual(playback_events._aired_episode_cap(ids), 0)
        week = datetime.timedelta(days=7)
        schedule = [{"episode": 9, "at": now - week}, {"episode": 10, "at": now - datetime.timedelta(hours=1)}, {"episode": 11, "at": now + week}]
        with patch("app.services.db.db", fake_db(None, schedule)):
            self.assertEqual(playback_events._aired_episode_cap(ids), 10)
        finished = [{"episode": 12, "at": now - week}]
        with patch("app.services.db.db", fake_db({"status": "FINISHED", "nextAiringEpisode": None}, finished)):
            self.assertIsNone(playback_events._aired_episode_cap(ids))

    async def test_nuvio_unreadable_history_reports_why(self):
        from app.services import nuvio_watched_push
        from app.api import nuvio

        grant = {"account_id": "acc", "_id": "u1"}
        profile = types.SimpleNamespace(index=1)
        # A server that ignores the page number would otherwise be read until the limit.
        rows = [{"id": str(n), "content_id": "tt1", "content_type": "series", "season": 1, "episode": n}
                for n in range(nuvio.PAGE_SIZE)]
        why = []
        with (
            patch.object(nuvio, "profiles", AsyncMock(return_value=[profile])),
            patch.object(nuvio_watched_push.nuvio_user_auth, "linked_profile", return_value=profile),
            patch.object(nuvio, "watched_cursor", AsyncMock(return_value=5)),
            patch.object(nuvio, "watched_page", AsyncMock(return_value=rows)),
        ):
            self.assertIsNone(await nuvio_watched_push._read_watched(lambda op: op("t"), grant, {"kitsu:1": "series"}, why))
        self.assertEqual(why, ["nuvio_duplicate_page"])

    def test_airing_show_without_kitsu_count_uses_tracker_count(self):
        from app.services.watched_titles import _series_total

        self.assertEqual(_series_total({"episodeCount": None}, [], 12), 12)
        self.assertEqual(_series_total({"episodeCount": 24}, [], 12), 12)
        self.assertEqual(_series_total({"episodeCount": None}, [], None), 0)

    def test_c2_rec_filters_exclude_tv_special_cm_pv_and_music(self):
        user = {"hide_nsfw": True}
        for fmt in ("TV_SPECIAL", "CM", "PV", "MUSIC"):
            item = {"name": "Test Anime", "format": fmt, "year": 2022, "anilist_id": "1"}
            self.assertFalse(rec_filters.matches_filters(item, user), fmt)


if __name__ == "__main__":
    unittest.main()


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
