import tests  # noqa: F401  isort: skip

import datetime
import unittest
from unittest.mock import MagicMock, patch

import mongomock

from app.routes.meta.stremio import map_kitsu_to_stremio
from app.services import tmdb_images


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


class TestBackdropLanguageFilter(unittest.TestCase):
    def test_foreign_text_backdrops_are_dropped(self):
        from app.services.tmdb_images import rank_tmdb_backdrops

        urls = rank_tmdb_backdrops([
            {"path": "/ko.jpg", "width": 1920, "lang": "ko", "votes": 9},
            {"path": "/en.jpg", "width": 1920, "lang": "en", "votes": 5},
            {"path": "/xx.jpg", "width": 1920, "lang": None, "votes": 1},
        ])
        self.assertEqual([u.rsplit("/", 1)[1] for u in urls], ["xx.jpg", "en.jpg"])
