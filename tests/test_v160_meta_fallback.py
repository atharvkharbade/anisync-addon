import tests  # noqa: F401  isort: skip

import unittest
from unittest.mock import AsyncMock, patch

from app.routes.meta import fallback


def _media(**overrides):
    media = {
        "id": 206425,
        "idMal": 63088,
        "title": {"english": "Frieren Part 3", "romaji": "Sousou no Frieren Part 3", "native": "葬送のフリーレン"},
        "description": "A mage<br>travels &amp; remembers.",
        "coverImage": {"extraLarge": "https://img/cover.jpg"},
        "bannerImage": "https://img/banner.jpg",
        "episodes": 3,
        "format": "TV",
        "status": "FINISHED",
        "isAdult": False,
        "startDate": {"year": 2026, "month": 10, "day": 2},
        "genres": ["Fantasy"],
        "nextAiringEpisode": None,
    }
    media.update(overrides)
    return {"data": {"Media": media}}


class TestFallbackMeta(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        fallback._cache.clear()

    async def test_anilist_page_with_numbered_episodes(self):
        with patch.object(fallback.anilist_api, "_gql", AsyncMock(return_value=_media())):
            meta = await fallback.build_fallback_meta("anilist:206425", mal_id=None, anilist_id="206425")
        self.assertEqual(meta["name"], "Frieren Part 3")
        self.assertEqual(meta["type"], "series")
        self.assertEqual(meta["poster"], "https://img/cover.jpg")
        self.assertEqual(meta["description"], "A mage\ntravels & remembers.")
        self.assertEqual([v["id"] for v in meta["videos"]], ["anilist:206425:1", "anilist:206425:2", "anilist:206425:3"])
        self.assertEqual(meta["releaseInfo"], "2026")

    async def test_airing_show_lists_only_aired_episodes_and_title_language(self):
        data = _media(episodes=12, nextAiringEpisode={"episode": 4})
        with patch.object(fallback.anilist_api, "_gql", AsyncMock(return_value=data)):
            meta = await fallback.build_fallback_meta("mal:63088", mal_id="63088", anilist_id=None, title_language="romaji")
        self.assertEqual(meta["name"], "Sousou no Frieren Part 3")
        self.assertEqual(len(meta["videos"]), 3)
        self.assertEqual(meta["videos"][0]["id"], "mal:63088:1")

    async def test_movie_has_no_episode_list(self):
        with patch.object(fallback.anilist_api, "_gql", AsyncMock(return_value=_media(format="MOVIE", episodes=1))):
            meta = await fallback.build_fallback_meta("anilist:1", mal_id=None, anilist_id="1")
        self.assertEqual(meta["type"], "movie")
        self.assertNotIn("videos", meta)

    async def test_adult_title_hidden_when_sfw(self):
        with patch.object(fallback.anilist_api, "_gql", AsyncMock(return_value=_media(isAdult=True))):
            self.assertIsNone(await fallback.build_fallback_meta("anilist:2", mal_id=None, anilist_id="2"))

    async def test_mal_only_title_falls_back_to_jikan(self):
        jikan = {
            "title": "Hebi", "title_english": None, "title_japanese": "蛇", "synopsis": "Snakes.", "type": "ONA",
            "episodes": 2, "images": {"jpg": {"large_image_url": "https://img/hebi.jpg"}},
            "aired": {"prop": {"from": {"year": 2025, "month": 5, "day": 1}}}, "genres": [{"name": "Drama"}],
        }
        with patch.object(fallback.anilist_api, "_gql", AsyncMock(return_value={"data": {"Media": None}})), \
             patch.object(fallback.jikan_api, "get_anime_by_id", AsyncMock(return_value=jikan)):
            meta = await fallback.build_fallback_meta("mal:61080", mal_id="61080", anilist_id=None)
        self.assertEqual(meta["name"], "Hebi")
        self.assertEqual(meta["poster"], "https://img/hebi.jpg")
        self.assertEqual(len(meta["videos"]), 2)

    async def test_unknown_everywhere_returns_none(self):
        with patch.object(fallback.anilist_api, "_gql", AsyncMock(side_effect=RuntimeError("404"))), \
             patch.object(fallback.jikan_api, "get_anime_by_id", AsyncMock(return_value=None)):
            self.assertIsNone(await fallback.build_fallback_meta("mal:60517", mal_id="60517", anilist_id=None))


if __name__ == "__main__":
    unittest.main()
