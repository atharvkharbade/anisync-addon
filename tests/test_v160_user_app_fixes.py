import tests  # noqa: F401  isort: skip

import datetime
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import mongomock

from app.api import anilist as anilist_api
from app.lib import meta_providers
from app.routes.catalog.formatting import format_catalog_metas_async, get_kitsu_title
from app.routes.meta.stremio import map_kitsu_to_stremio
from app.services import anilist_service, english_titles, mal_service, tmdb_images


class TestFinishedSpecialEpisodeCap(unittest.TestCase):
    def test_ocean_waves_finished_count_caps_split_anizip_episodes(self):
        kitsu = {
            "data": {
                "id": "666",
                "type": "anime",
                "attributes": {
                    "canonicalTitle": "Umi ga Kikoeru",
                    "titles": {"en": "Ocean Waves"},
                    "subtype": "special",
                    "status": "finished",
                    "episodeCount": 1,
                },
            }
        }
        anizp = {
            "episodeCount": 1,
            "episodes": {str(i): {"episodeNumber": i, "title": {"en": f"Part {i}"}} for i in range(1, 7)},
        }
        meta = map_kitsu_to_stremio(kitsu, "kitsu:666", anizp_data=anizp, canonical_total_episodes=None)
        self.assertEqual(len(meta["videos"]), 1)

    def test_airing_show_with_extra_anizip_episodes_is_not_capped(self):
        kitsu = {
            "data": {
                "id": "100",
                "type": "anime",
                "attributes": {
                    "canonicalTitle": "Airing Show",
                    "subtype": "tv",
                    "status": "current",
                    "episodeCount": 1,
                },
            }
        }
        anizp = {
            "episodeCount": 1,
            "episodes": {str(i): {"episodeNumber": i} for i in range(1, 5)},
        }
        meta = map_kitsu_to_stremio(kitsu, "kitsu:100", anizp_data=anizp)
        self.assertEqual(len(meta["videos"]), 4)

    def test_finished_show_with_disagreeing_counts_is_not_capped(self):
        kitsu = {
            "data": {
                "id": "101",
                "type": "anime",
                "attributes": {
                    "canonicalTitle": "Disagreeing Show",
                    "subtype": "tv",
                    "status": "finished",
                    "episodeCount": 12,
                },
            }
        }
        anizp = {
            "episodeCount": 13,
            "episodes": {str(i): {"episodeNumber": i} for i in range(1, 14)},
        }
        meta = map_kitsu_to_stremio(kitsu, "kitsu:101", anizp_data=anizp)
        self.assertEqual(len(meta["videos"]), 13)


class TestEnglishTitleOverrides(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        english_titles._inflight.clear()

    def test_show_page_prefers_anilist_english_title_for_english_only(self):
        kitsu = {
            "data": {
                "id": "45597",
                "type": "anime",
                "attributes": {
                    "canonicalTitle": "Suzume no Tojimari",
                    "titles": {
                        "en": "Sparrow's Door Tightening",
                        "en_jp": "Suzume no Tojimari",
                        "ja_jp": "すずめの戸締まり",
                    },
                    "subtype": "movie",
                    "episodeCount": 1,
                },
            }
        }
        anizp = {"titles": {"en": "Suzume (2022)", "ja": "すずめの戸締まり"}}

        m_en = map_kitsu_to_stremio(kitsu, "kitsu:45597", anizp_data=anizp, title_language="english", english_title="Suzume")
        self.assertEqual(m_en["name"], "Suzume")

        # AniZip's own English label is never used; without an AniList title, Kitsu's English title stays.
        m_fallback = map_kitsu_to_stremio(kitsu, "kitsu:45597", anizp_data=anizp, title_language="english")
        self.assertEqual(m_fallback["name"], "Sparrow's Door Tightening")

        m_romaji = map_kitsu_to_stremio(kitsu, "kitsu:45597", anizp_data=anizp, title_language="romaji", english_title="Suzume")
        self.assertEqual(m_romaji["name"], "Suzume no Tojimari")

        m_jp = map_kitsu_to_stremio(kitsu, "kitsu:45597", anizp_data=anizp, title_language="japanese", english_title="Suzume")
        self.assertEqual(m_jp["name"], "すずめの戸締まり")

    def test_episode_titles_replace_anizip_backticks(self):
        kitsu = {"data": {"id": "12", "type": "anime", "attributes": {
            "canonicalTitle": "One Piece", "titles": {"en": "One Piece"}, "subtype": "tv", "episodeCount": 1}}}
        anizp = {"episodes": {"1": {"episode": "1", "episodeNumber": 1, "title": {"en": "I`m Luffy!"}}}}
        meta = map_kitsu_to_stremio(kitsu, "kitsu:12", anizp_data=anizp, title_language="english")
        titles = [video["title"] for video in meta["videos"]]
        self.assertTrue(titles and all("`" not in title for title in titles), titles)
        self.assertIn("I\u2019m Luffy!", titles)

    def test_get_kitsu_title_prefers_map_when_english(self):
        attrs = {
            "canonicalTitle": "Suzume no Tojimari",
            "titles": {"en": "Sparrow's Door Tightening", "en_jp": "Suzume no Tojimari", "ja_jp": "すずめの戸締まり"},
        }
        self.assertEqual(get_kitsu_title(attrs, "english", kitsu_id="45597", english_titles={"45597": "Suzume"}), "Suzume")
        self.assertEqual(get_kitsu_title(attrs, "english", kitsu_id="999", english_titles={"45597": "Suzume"}), "Sparrow's Door Tightening")
        self.assertEqual(get_kitsu_title(attrs, "romaji", kitsu_id="45597", english_titles={"45597": "Suzume"}), "Suzume no Tojimari")
        self.assertEqual(get_kitsu_title(attrs, "japanese", kitsu_id="45597", english_titles={"45597": "Suzume"}), "すずめの戸締まり")

    async def test_format_catalog_metas_uses_cache_and_warms_missing(self):
        db = mongomock.MongoClient()["anisync_en_title_test"]
        now = datetime.datetime.now(datetime.UTC)
        db.english_title_cache.insert_one({"_id": "45597", "title": "Suzume", "expires_at": now + datetime.timedelta(days=5)})

        metas = [
            {
                "id": "kitsu:45597",
                "kitsu_id": "45597",
                "type": "movie",
                "name": "Sparrow's Door Tightening",
                "title_obj": {"canonicalTitle": "Suzume no Tojimari", "titles": {"en": "Sparrow's Door Tightening"}},
                "poster": "https://img/45597.jpg",
            },
            {
                "id": "kitsu:777",
                "kitsu_id": "777",
                "type": "series",
                "name": "Original Kitsu En",
                "title_obj": {"canonicalTitle": "Orig", "titles": {"en": "Original Kitsu En"}},
                "poster": "https://img/777.jpg",
            },
        ]
        scheduled = []
        with (
            patch("app.services.db.db", db),
            patch.object(english_titles, "db", db),
            patch.object(meta_providers, "enrich_catalog_metas_artwork", return_value={}),
            patch.object(meta_providers, "_schedule_bg", side_effect=lambda fn: scheduled.append(fn)),
            patch.object(english_titles, "bg_warm_english_titles", MagicMock()) as warm_mock,
        ):
            formatted = await format_catalog_metas_async(
                metas,
                {"uid": "u1", "title_language": "english", "hide_nsfw": False, "poster_provider": "none"},
                "anime",
                "anisync_search",
            )

        self.assertEqual(formatted[0]["name"], "Suzume")
        self.assertEqual(formatted[1]["name"], "Original Kitsu En")
        self.assertEqual(len(scheduled), 1)
        scheduled[0]()
        warm_mock.assert_called_once_with(["777"])

    async def test_bg_warm_english_titles_batches_anilist_and_caches_result(self):
        db = mongomock.MongoClient()["anisync_en_warm_test"]
        db.fribb_mappings.insert_many([
            {"kitsu_id": 45597, "anilist_id": 140960},
            {"kitsu_id": 777, "anilist_id": 7770},
        ])
        fake_gql = AsyncMock(
            return_value={
                "data": {
                    "Page": {
                        "media": [
                            {"id": 140960, "title": {"english": "Suzume"}},
                            {"id": 7770, "title": {"english": None}},
                        ]
                    }
                }
            }
        )
        with (
            patch.object(english_titles, "db", db),
            patch("app.api.anilist._gql", fake_gql),
        ):
            await english_titles.bg_warm_english_titles(["45597", "777", "888"])
            cached = english_titles.read_english_titles_cache(["45597", "777", "888"])

        self.assertEqual(cached["45597"], "Suzume")
        self.assertIsNone(cached["777"])
        self.assertIsNone(cached["888"])
        fake_gql.assert_awaited_once()


class TestLocalizedTmdbLogos(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmdb_images._inflight.clear()

    def test_ranking_picks_language_prefers_png_and_falls_back(self):
        logos = [
            {"path": "/ja_logo.png", "width": 500, "lang": "ja", "votes": 9.0, "vote_count": 5},
            {"path": "/en_svg.svg", "width": 800, "lang": "en", "votes": 10.0, "vote_count": 8},
            {"path": "/en_png.png", "width": 500, "lang": "en", "votes": 7.0, "vote_count": 2},
            {"path": "/fr_png.png", "width": 400, "lang": "fr", "votes": 5.0, "vote_count": 1},
        ]
        kitsu = {"data": {"id": "7169", "type": "anime", "attributes": {"canonicalTitle": "Oregairu"}}}
        anizp = {"images": [{"coverType": "Clearlogo", "url": "https://img/anizp_jp.png"}]}

        m_en = map_kitsu_to_stremio(kitsu, "kitsu:7169", anizp_data=anizp, title_language="english", tmdb_logos=logos)
        self.assertEqual(m_en["logo"], "https://image.tmdb.org/t/p/w500/en_png.png")

        m_jp = map_kitsu_to_stremio(kitsu, "kitsu:7169", anizp_data=anizp, title_language="japanese", tmdb_logos=logos)
        self.assertEqual(m_jp["logo"], "https://image.tmdb.org/t/p/w500/ja_logo.png")

        m_fr = map_kitsu_to_stremio(
            kitsu, "kitsu:7169", anizp_data=anizp, title_language="english", metadata_language="fra", tmdb_logos=logos
        )
        self.assertEqual(m_fr["logo"], "https://image.tmdb.org/t/p/w500/fr_png.png")

        # No TMDB logo in requested lang or English when French requested? Actually English fallback exists; test German -> English
        m_de = map_kitsu_to_stremio(
            kitsu, "kitsu:7169", anizp_data=anizp, title_language="english", metadata_language="deu", tmdb_logos=logos
        )
        self.assertEqual(m_de["logo"], "https://image.tmdb.org/t/p/w500/en_png.png")

        # No TMDB logos -> old order preserved
        m_none = map_kitsu_to_stremio(kitsu, "kitsu:7169", anizp_data=anizp, title_language="english", tmdb_logos=None)
        self.assertEqual(m_none["logo"], "https://img/anizp_jp.png")

        # Japanese mode without TMDB ja logo keeps AniZip before TMDB en
        m_jp_no_ja = map_kitsu_to_stremio(
            kitsu,
            "kitsu:7169",
            anizp_data=anizp,
            title_language="japanese",
            tmdb_logos=[{"path": "/en_png.png", "width": 500, "lang": "en", "votes": 8.0, "vote_count": 2}],
        )
        self.assertEqual(m_jp_no_ja["logo"], "https://img/anizp_jp.png")

    async def test_legacy_cache_misses_logos_only_and_fetch_supports_tv_and_movie_without_lang_filter(self):
        db = mongomock.MongoClient()["anisync_tmdb_logos_test"]
        now = datetime.datetime.now(datetime.UTC)
        db.tmdb_images_cache.insert_one({
            "_id": "tv:65676",
            "backdrops": [{"path": "/bd.jpg", "width": 1920, "lang": None, "votes": 8.0, "vote_count": 2}],
            "expires_at": now + datetime.timedelta(days=5),
        })

        seen_requests = []

        async def fake_get(url, headers=None, params=None, timeout=10):
            seen_requests.append((url, params))
            resp = MagicMock()
            resp.status_code = 200
            resp.raise_for_status = MagicMock()
            resp.json.return_value = {
                "backdrops": [
                    {"file_path": "/bd_txt.jpg", "width": 1920, "iso_639_1": "en", "vote_average": 9.0, "vote_count": 5},
                    {"file_path": "/bd_clean.jpg", "width": 1920, "iso_639_1": None, "vote_average": 8.0, "vote_count": 4},
                ],
                "logos": [
                    {"file_path": "/logo_ja.png", "width": 500, "iso_639_1": "ja", "vote_average": 8.0, "vote_count": 2},
                    {"file_path": "/logo_en.png", "width": 500, "iso_639_1": "en", "vote_average": 9.0, "vote_count": 3},
                ],
            }
            return resp

        fake_client = MagicMock()
        fake_client.get = fake_get

        with (
            patch.object(tmdb_images, "db", db),
            patch.object(tmdb_images, "get_client", return_value=fake_client),
            patch.object(tmdb_images, "has_credentials", return_value=True),
        ):
            self.assertIn("65676", tmdb_images.read_tmdb_images_cache(["65676"]))
            self.assertEqual(tmdb_images.read_tmdb_logos_cache(["tv:65676"]), {})

            await tmdb_images.bg_warm_tmdb_images(["tv:65676", "movie:65676"])
            logos_map = tmdb_images.read_tmdb_logos_cache(["tv:65676", "movie:65676"])

        self.assertEqual(len(seen_requests), 2)
        for url, params in seen_requests:
            self.assertNotIn("include_image_language", params or {})
            self.assertTrue(
                url.endswith("/3/tv/65676/images") or url.endswith("/3/movie/65676/images"),
                url,
            )
        self.assertIn("tv:65676", logos_map)
        self.assertIn("movie:65676", logos_map)
        self.assertEqual(
            tmdb_images.rank_tmdb_backdrops(db.tmdb_images_cache.find_one({"_id": "tv:65676"})["backdrops"]),
            ["https://image.tmdb.org/t/p/w1280/bd_clean.jpg", "https://image.tmdb.org/t/p/w1280/bd_txt.jpg"],
        )


class TestDirectCompletedStartDates(unittest.IsolatedAsyncioTestCase):
    async def test_anilist_direct_completed_sets_started_at_once(self):
        self.assertIn("startedAt", anilist_api.MEDIA_QUERY)
        self.assertIn("$startedAt: FuzzyDateInput", anilist_api.SAVE_MUTATION)

        today = datetime.datetime.now(datetime.UTC).date()
        expected_date = {"year": today.year, "month": today.month, "day": today.day}
        user = {"uid": "u1", "anilist_token": "tok", "anilist_consecutive_auth_errors": 0}

        # Unlisted / fresh show jumped to ep 13 (Completed) -> sends started_at = today
        media_unlisted = {
            "id": 999,
            "title": {"english": "Fragrant Flower"},
            "episodes": 13,
            "format": "TV",
            "mediaListEntry": None,
        }
        save_mock = AsyncMock(return_value={"status": "COMPLETED", "progress": 13})
        with (
            patch.object(anilist_service.al_api, "get_media_status", AsyncMock(return_value=media_unlisted)),
            patch.object(anilist_service.al_api, "save_entry", save_mock),
        ):
            await anilist_service.sync_anilist_result(user, "999", 13, True)
        self.assertEqual(save_mock.await_args.kwargs.get("started_at"), expected_date)

        # Unset startedAt dict with null year also counts as missing
        media_null_start = {
            "id": 999,
            "title": {"english": "Fragrant Flower"},
            "episodes": 13,
            "format": "TV",
            "mediaListEntry": {"progress": 0, "status": "PLANNING", "repeat": 0, "startedAt": {"year": None, "month": None, "day": None}},
        }
        save_null = AsyncMock(return_value={"status": "COMPLETED", "progress": 13})
        with (
            patch.object(anilist_service.al_api, "get_media_status", AsyncMock(return_value=media_null_start)),
            patch.object(anilist_service.al_api, "save_entry", save_null),
        ):
            await anilist_service.sync_anilist_result(user, "999", 13, True)
        self.assertEqual(save_null.await_args.kwargs.get("started_at"), expected_date)

        # Entry with progress > 0 -> no started_at sent
        media_in_progress = {
            "id": 999,
            "title": {"english": "Fragrant Flower"},
            "episodes": 13,
            "format": "TV",
            "mediaListEntry": {"progress": 5, "status": "CURRENT", "repeat": 0, "startedAt": {"year": None}},
        }
        save_prog = AsyncMock(return_value={"status": "COMPLETED", "progress": 13})
        with (
            patch.object(anilist_service.al_api, "get_media_status", AsyncMock(return_value=media_in_progress)),
            patch.object(anilist_service.al_api, "save_entry", save_prog),
        ):
            await anilist_service.sync_anilist_result(user, "999", 13, True)
        self.assertNotIn("started_at", save_prog.await_args.kwargs)

        # Entry with existing startedAt -> never overwritten
        media_has_start = {
            "id": 999,
            "title": {"english": "Fragrant Flower"},
            "episodes": 13,
            "format": "TV",
            "mediaListEntry": {"progress": 0, "status": "CURRENT", "repeat": 0, "startedAt": {"year": 2025, "month": 1, "day": 1}},
        }
        save_keep = AsyncMock(return_value={"status": "COMPLETED", "progress": 13})
        with (
            patch.object(anilist_service.al_api, "get_media_status", AsyncMock(return_value=media_has_start)),
            patch.object(anilist_service.al_api, "save_entry", save_keep),
        ):
            await anilist_service.sync_anilist_result(user, "999", 13, True)
        self.assertNotIn("started_at", save_keep.await_args.kwargs)

        # Rewatch -> no started_at sent
        media_rewatch = {
            "id": 999,
            "title": {"english": "Fragrant Flower"},
            "episodes": 13,
            "format": "TV",
            "mediaListEntry": {"progress": 0, "status": "REPEATING", "repeat": 1, "startedAt": {"year": None}},
        }
        save_rw = AsyncMock(return_value={"status": "COMPLETED", "progress": 13})
        with (
            patch.object(anilist_service.al_api, "get_media_status", AsyncMock(return_value=media_rewatch)),
            patch.object(anilist_service.al_api, "save_entry", save_rw),
        ):
            await anilist_service.sync_anilist_result(user, "999", 13, True)
        self.assertNotIn("started_at", save_rw.await_args.kwargs)

    def test_mal_watch_dates_for_direct_completed_movie_and_rewatch(self):
        today_str = datetime.date.today().strftime("%Y-%m-%d")

        # Unlisted / fresh jump to episode 13 -> start == finish == today
        self.assertEqual(mal_service._watch_dates(None, 13, 13), (today_str, today_str))
        self.assertEqual(mal_service._watch_dates({"num_episodes_watched": 0}, 13, 13), (today_str, today_str))

        # Progress > 0 -> no start date added, finish date set
        self.assertEqual(mal_service._watch_dates({"num_episodes_watched": 5}, 13, 13), ("", today_str))

        # Existing start_date preserved
        self.assertEqual(
            mal_service._watch_dates({"num_episodes_watched": 0, "start_date": "2025-02-03"}, 13, 13),
            ("2025-02-03", today_str),
        )

        # Rewatch -> empty tuple
        self.assertEqual(
            mal_service._watch_dates({"num_episodes_watched": 0, "is_rewatching": True}, 13, 13),
            ("", ""),
        )

        # 1-episode movie -> start == finish == today
        self.assertEqual(mal_service._watch_dates(None, 1, 1), (today_str, today_str))


class TestMovieImdbIdField(unittest.TestCase):
    def test_movie_includes_valid_imdb_id_and_series_never_does(self):
        movie_kitsu = {
            "data": {
                "id": "45597",
                "type": "anime",
                "attributes": {"canonicalTitle": "Suzume", "subtype": "movie", "episodeCount": 1},
            }
        }
        series_kitsu = {
            "data": {
                "id": "269",
                "type": "anime",
                "attributes": {"canonicalTitle": "Bleach", "subtype": "tv", "episodeCount": 366},
            }
        }
        anizp = {"mappings": {"imdb_id": "tt16428256"}}
        movie_meta = map_kitsu_to_stremio(movie_kitsu, "kitsu:45597", anizp_data=anizp)
        self.assertEqual(movie_meta["type"], "movie")
        self.assertEqual(movie_meta.get("imdb_id"), "tt16428256")

        series_meta = map_kitsu_to_stremio(series_kitsu, "kitsu:269", anizp_data={"mappings": {"imdb_id": "tt0434665"}})
        self.assertEqual(series_meta["type"], "series")
        self.assertNotIn("imdb_id", series_meta)

        bad_imdb_meta = map_kitsu_to_stremio(movie_kitsu, "kitsu:45597", anizp_data={"mappings": {"imdb_id": "bad123"}})
        self.assertNotIn("imdb_id", bad_imdb_meta)


if __name__ == "__main__":
    unittest.main()


class TestEnglishTitleTidy(unittest.TestCase):
    def test_backtick_apostrophe_is_fixed(self):
        from app.services.english_titles import tidy_english_title

        self.assertEqual(tidy_english_title(" Frieren: Beyond Journey`s End "), "Frieren: Beyond Journey’s End")
        self.assertEqual(tidy_english_title(None), "")
        self.assertEqual(tidy_english_title("Suzume"), "Suzume")


class TestBackdropLanguageFilter(unittest.TestCase):
    def test_foreign_text_backdrops_are_dropped(self):
        from app.services.tmdb_images import rank_tmdb_backdrops

        urls = rank_tmdb_backdrops([
            {"path": "/ko.jpg", "width": 1920, "lang": "ko", "votes": 9},
            {"path": "/en.jpg", "width": 1920, "lang": "en", "votes": 5},
            {"path": "/xx.jpg", "width": 1920, "lang": None, "votes": 1},
        ])
        self.assertEqual([u.rsplit("/", 1)[1] for u in urls], ["xx.jpg", "en.jpg"])
