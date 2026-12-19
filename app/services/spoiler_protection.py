"""Spoiler protection helpers for unwatched episode thumbnails and descriptions."""

from __future__ import annotations

import hashlib
import hmac
import io
import urllib.parse

from PIL import Image, ImageFilter

from config import Config

SPOILER_PROTECTION_MODES = ("off", "airing", "finished", "all")
MAX_BLUR_IMAGE_BYTES = 10 * 1024 * 1024
MAX_BLUR_IMAGE_PIXELS = 40_000_000
MAX_BLUR_WIDTH = 640
MAX_BLUR_REDIRECTS = 3

TRUSTED_THUMBNAIL_DOMAINS = (
    "myanimelist.net",
    "anilist.co",
    "simkl.in",
    "simkl.com",
    "kitsu.io",
    "kitsu.app",
    "fanart.tv",
    "metahub.space",
    "ratingposterdb.com",
    "topposters.com",
    "top-posters.com",
    "btttr.cc",
    "tmdb.org",
    "thetvdb.com",
)


def normalize_spoiler_protection(value) -> str:
    """Normalize the spoiler_protection preference to a valid mode."""
    if not isinstance(value, str):
        return "off"
    mode = value.strip().lower()
    return mode if mode in SPOILER_PROTECTION_MODES else "off"


def is_trusted_thumbnail_url(url: str) -> bool:
    """Allow only http/https URLs pointing at known anime metadata CDNs."""
    try:
        parsed = urllib.parse.urlparse(url)
        if parsed.scheme not in ("http", "https"):
            return False
        host = (parsed.hostname or "").lower()
        if not host:
            return False
        return any(host == domain or host.endswith(f".{domain}") for domain in TRUSTED_THUMBNAIL_DOMAINS)
    except Exception:
        return False


def sign_blur_url(url: str) -> str:
    """Compute the 32-char lowercase hex HMAC-SHA256 signature for an image URL."""
    secret = (Config.SECRET_KEY or "").encode("utf-8")
    return hmac.new(secret, url.encode("utf-8"), hashlib.sha256).hexdigest()[:32]


def verify_blur_signature(url: str, sig: str | None) -> bool:
    """Validate that sig is 32 ASCII hex chars matching the HMAC of url."""
    if not isinstance(url, str) or not isinstance(sig, str):
        return False
    if len(sig) != 32 or not sig.isascii():
        return False
    if any(ch not in "0123456789abcdefABCDEF" for ch in sig):
        return False
    expected = sign_blur_url(url)
    return hmac.compare_digest(sig.lower(), expected)


def blur_thumbnail_url(url: str, *, base_url: str | None = None) -> str:
    """Build the public signed /blur/thumb.jpg URL for a thumbnail."""
    base = (base_url or f"{Config.PROTOCOL}://{Config.REDIRECT_URL}").rstrip("/")
    encoded_url = urllib.parse.quote(url, safe="")
    sig = sign_blur_url(url)
    return f"{base}/blur/thumb.jpg?url={encoded_url}&sig={sig}"


def render_blurred_thumbnail(img_bytes: bytes) -> bytes:
    """Check pixel dimensions from header, downscale to <=640px, blur, and encode JPEG."""
    with Image.open(io.BytesIO(img_bytes)) as img:
        w, h = img.size
        if w <= 0 or h <= 0 or (w * h) > MAX_BLUR_IMAGE_PIXELS:
            raise ValueError("Image dimensions exceed safety limits")

        if "A" in img.getbands():
            rgba = img.convert("RGBA")
            canvas = Image.new("RGB", rgba.size, (0, 0, 0))
            canvas.paste(rgba, mask=rgba.split()[-1])
            rgb = canvas
        elif img.mode != "RGB":
            rgb = img.convert("RGB")
        else:
            rgb = img.copy()

    if w > MAX_BLUR_WIDTH:
        new_h = max(1, round(h * (MAX_BLUR_WIDTH / w)))
        rgb = rgb.resize((MAX_BLUR_WIDTH, new_h), Image.Resampling.LANCZOS)
        w = MAX_BLUR_WIDTH

    blurred = rgb.filter(ImageFilter.GaussianBlur(radius=0.08 * w))
    out = io.BytesIO()
    blurred.save(out, format="JPEG", quality=80, optimize=True)
    return out.getvalue()


def should_protect_spoilers(mode: str, *, is_movie: bool, is_airing: bool) -> bool:
    """Return True when spoiler protection applies to the resolved show."""
    if is_movie:
        return False
    mode = normalize_spoiler_protection(mode)
    if mode == "all":
        return True
    if mode == "airing":
        return is_airing
    if mode == "finished":
        return not is_airing
    return False


def apply_spoiler_protection(meta: dict, watched_progress: int, *, base_url: str | None = None) -> None:
    """Blank overviews and rewrite/drop thumbnails for unwatched series episodes."""
    videos = meta.get("videos")
    if not isinstance(videos, list):
        return
    progress = int(watched_progress or 0)
    for video in videos:
        if not isinstance(video, dict):
            continue
        episode = video.get("episode")
        if not isinstance(episode, (int, float)) or episode <= progress:
            continue
        video["overview"] = ""
        thumb = video.get("thumbnail")
        if thumb:
            if isinstance(thumb, str) and is_trusted_thumbnail_url(thumb):
                video["thumbnail"] = blur_thumbnail_url(thumb, base_url=base_url)
            else:
                video["thumbnail"] = None
