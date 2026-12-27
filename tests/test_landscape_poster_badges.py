import tests  # noqa: F401  isort: skip

import io
import unittest
import urllib.parse
from PIL import Image

from app.routes.poster import _render_modified_poster_sync
from app.routes.catalog import format_catalog_metas


def create_dummy_image(width: int, height: int, color=(40, 40, 60)) -> bytes:
    img = Image.new("RGB", (width, height), color)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=90)
    buf.seek(0)
    return buf.read()


class TestLandscapePosterBadges(unittest.TestCase):
    def test_classic_landscape_rendering(self):
        """Verify Classic design renders cleanly on a 16:9 widescreen landscape banner."""
        raw_bytes = create_dummy_image(1280, 720, color=(35, 45, 70))

        # Render Classic landscape badge with all 3 trackers
        out_bytes = _render_modified_poster_sync(raw_bytes, tracker="mal+anilist+simkl", badge_style="classic", shape="landscape")
        assert isinstance(out_bytes, bytes)
        assert len(out_bytes) > 0

        # Load output and inspect dimensions & bottom bar color
        res_img = Image.open(io.BytesIO(out_bytes))
        assert res_img.size == (1280, 720)

        # Bottom edge pixel should be solid black (0, 0, 0) from the classic bar
        bottom_pixel = res_img.getpixel((640, 715))
        assert bottom_pixel[0] < 5 and bottom_pixel[1] < 5 and bottom_pixel[2] < 5, f"Expected black bar, got {bottom_pixel}"

    def test_modern_landscape_rendering(self):
        """Verify Modern design renders with liquid glass top and bottom badges on a 16:9 image."""
        raw_bytes = create_dummy_image(1280, 720, color=(45, 65, 105))

        # Render Modern landscape badge
        out_bytes = _render_modified_poster_sync(raw_bytes, tracker="mal+anilist+simkl", badge_style="modern", shape="landscape")
        assert isinstance(out_bytes, bytes)
        assert len(out_bytes) > 0

        res_img = Image.open(io.BytesIO(out_bytes))
        assert res_img.size == (1280, 720)

    def test_auto_detection_landscape_aspect_ratio(self):
        """Verify that images with width/height >= 1.25 are automatically treated as landscape even without shape='landscape'."""
        raw_bytes = create_dummy_image(1920, 1080)

        out_bytes = _render_modified_poster_sync(raw_bytes, tracker="anilist", badge_style="classic")
        res_img = Image.open(io.BytesIO(out_bytes))
        assert res_img.size == (1920, 1080)

        # Bottom edge should have classic bar
        bottom_pixel = res_img.getpixel((960, 1070))
        assert bottom_pixel[0] < 5 and bottom_pixel[1] < 5 and bottom_pixel[2] < 5

    def test_portrait_backward_compatibility(self):
        """Verify portrait 2:3 posters continue to render using portrait scaling and layout."""
        raw_bytes = create_dummy_image(300, 450)

        out_classic = _render_modified_poster_sync(raw_bytes, tracker="mal", badge_style="classic", shape="poster")
        img_classic = Image.open(io.BytesIO(out_classic))
        assert img_classic.size == (300, 450)

        out_modern = _render_modified_poster_sync(raw_bytes, tracker="simkl", badge_style="modern", shape="poster")
        img_modern = Image.open(io.BytesIO(out_modern))
        # Small posters are enlarged so the badge text stays sharp.
        assert img_modern.size == (450, 675)

    def test_format_catalog_metas_landscape_badging(self):
        """Verify that format_catalog_metas generates a landscape badged URL when catalog shape is landscape and item has new episode."""
        user = {
            "catalog_shapes": {"watchlist_watching": "landscape"},
            "badge_style": "modern"
        }

        dummy_metas = [
            {
                "id": "kitsu:99988877",
                "name": "Frieren",
                "poster": "https://anisync.example.com/user123/poster/1234_m_22.jpg?url=https%3A%2F%2Fcover.jpg&badge=new&tracker=mal&style=modern",
                "background": "https://banner.example.com/frieren_banner.jpg"
            },
            {
                "id": "kitsu:5678",
                "name": "One Piece",
                "poster": "https://cover.example.com/onepiece_cover.jpg",
                "background": "https://banner.example.com/onepiece_banner.jpg"
            }
        ]

        formatted = format_catalog_metas(dummy_metas, user, "anime", "watchlist_watching")
        assert len(formatted) == 2

        # Item 1 has badge=new -> poster should be transformed into landscape badge URL with banner image
        item1 = formatted[0]
        assert item1["posterShape"] == "landscape"
        assert "/poster/" in item1["poster"]
        assert "badge=new" in item1["poster"]
        assert "shape=landscape" in item1["poster"]
        assert "v=hd_land_v2" in item1["poster"] or "v=hd_land_v3" in item1["poster"]
        assert urllib.parse.quote_plus("https://banner.example.com/frieren_banner.jpg") in item1["poster"] or "https%3A%2F%2Fbanner.example.com%2Ffrieren_banner.jpg" in item1["poster"]

        # Item 2 does not have badge=new -> poster should simply be the clean background banner
        item2 = formatted[1]
        assert item2["posterShape"] == "landscape"
        assert item2["poster"] == "https://banner.example.com/onepiece_banner.jpg"

    def test_art_provider_bypassed_for_new_episodes(self):
        """Verify that when an item has a new episode badge, external art providers (RPDB, TOP Posters, Custom)
        are bypassed and the clean anime poster is used as the badge canvas, while non-badged items use RPDB."""
        user = {
            "poster_provider": "rpdb",
            "rpdb_api_key": "t2-valid-key",
            "badge_style": "modern",
        }

        dummy_metas = [
            {
                "id": "kitsu:1234",
                "name": "Bleach: Thousand-Year Blood War",
                "poster": "https://anisync.example.com/user123/poster/1234_m_22.jpg?url=https%3A%2F%2Fcover_clean.jpg&badge=new&tracker=mal&style=modern",
                "background": "https://banner.example.com/bleach_banner.jpg",
                "imdb_id": "tt14986406",
            },
            {
                "id": "kitsu:5678",
                "name": "Death Note",
                "poster": "https://cover.example.com/deathnote_clean.jpg",
                "background": "https://banner.example.com/deathnote_banner.jpg",
                "imdb_id": "tt0877057",
            },
        ]

        formatted = format_catalog_metas(dummy_metas, user, "anime", "mal_watching")
        assert len(formatted) == 2

        # Item 1 (New Episode) must keep the clean poster canvas in its badge URL, bypassing RPDB
        item1 = formatted[0]
        assert item1["is_badge"] is True
        assert "badge=new" in item1["poster"]
        assert "https%3A%2F%2Fcover_clean.jpg" in item1["poster"] or "https://cover_clean.jpg" in item1["poster"]
        assert "ratingposterdb.com" not in item1["poster"]

        # Item 2 (Regular, no badge) uses RPDB
        item2 = formatted[1]
        assert item2["is_badge"] is False
        assert "ratingposterdb.com" in item2["poster"]

    def test_portrait_row_keeps_a_clean_background(self):
        """In a portrait row only the poster gets the badge; the landscape version has it too."""
        user = {
            "catalog_shapes": {},  # Default portrait
            "badge_style": "modern",
        }

        dummy_metas = [
            {
                "id": "kitsu:99988866",
                "name": "THE GHOST IN THE SHELL",
                "poster": "https://anisync.example.com/user123/poster/1234_m_22.jpg?url=https%3A%2F%2Fgits_poster.jpg&badge=new&tracker=mal+anilist+simkl&style=modern",
                "background": "https://artworks.thetvdb.com/banners/v4/series/1234/backgrounds/gits_bg.jpg",
            },
            {
                "id": "kitsu:5678",
                "name": "Cowboy Bebop",
                "poster": "https://cover.example.com/bebop_cover.jpg",
                "background": "https://artworks.thetvdb.com/banners/v4/series/5678/backgrounds/bebop_bg.jpg",
            },
        ]

        formatted = format_catalog_metas(dummy_metas, user, "anime", "comb_watching")
        assert len(formatted) == 2

        item1 = formatted[0]
        # In portrait mode, poster remains 2:3 vertical badge for Stremio / portrait Nuvio
        assert item1["posterShape"] == "poster"
        assert "/poster/" in item1["poster"]
        assert "gits_poster.jpg" in item1["poster"]

        assert item1["background"] == "https://artworks.thetvdb.com/banners/v4/series/1234/backgrounds/gits_bg.jpg"
        for part in ("/poster/", "badge=new", "shape=landscape", "gits_bg.jpg", "v=hd_land_v3"):
            assert part in item1["landscape_poster"]

        # Non-badged item background remains the clean backdrop
        item2 = formatted[1]
        assert item2["posterShape"] == "poster"
        assert item2["background"] == "https://artworks.thetvdb.com/banners/v4/series/5678/backgrounds/bebop_bg.jpg"
