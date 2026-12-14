import asyncio
import io
import os
import urllib.parse

from PIL import Image, ImageDraw, ImageFilter, ImageFont
from quart import Blueprint, Response, abort, redirect, request

from app.lib.log import get_logger
from app.routes.utils import is_valid_user_id, rate_limit
from app.services.http import get_client
from app.services.spoiler_protection import (
    MAX_BLUR_IMAGE_BYTES,
    MAX_BLUR_REDIRECTS,
    is_trusted_thumbnail_url,
    render_blurred_thumbnail,
    verify_blur_signature,
)

# Guard against decompression bomb DoS attacks (cap max image dimension at 25MP)
logger = get_logger("meta")


Image.MAX_IMAGE_PIXELS = 25_000_000

poster_bp = Blueprint("poster", __name__)


def is_trusted_url(url: str) -> bool:
    return is_trusted_thumbnail_url(url)


FONT_CANDIDATES = [
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    "/usr/share/fonts/truetype/freefont/FreeSansBold.ttf",
    "/usr/share/fonts/truetype/noto/NotoSans-Bold.ttf",
    "DejaVuSans-Bold.ttf",
    "arialbd.ttf",
    "Arial Bold.ttf",
]


def _get_truetype_font(size: int):
    for candidate in FONT_CANDIDATES:
        try:
            return ImageFont.truetype(candidate, size)
        except Exception:
            continue
    try:
        return ImageFont.truetype("DejaVuSans.ttf", size)
    except Exception:
        pass
    return ImageFont.load_default()


def _draw_aa_glass_pill(
    img: Image.Image,
    overlay: Image.Image,
    x1: int,
    y1: int,
    x2: int,
    y2: int,
    blur_radius: int,
    glass_fill: tuple[int, int, int, int],
    glass_outline: tuple[int, int, int, int],
    outline_w: float,
    resample_filter,
    ss: int = 4,
) -> None:
    """Draw a 4x supersampled anti-aliased frosted-glass capsule pill onto img/overlay."""
    bw = x2 - x1
    bh = y2 - y1
    if bw <= 0 or bh <= 0:
        return
    rad = bh / 2.0

    try:
        mask_hi = Image.new("L", (bw * ss, bh * ss), 0)
        mask_draw = ImageDraw.Draw(mask_hi)
        if hasattr(mask_draw, "rounded_rectangle"):
            mask_draw.rounded_rectangle([(0, 0), (bw * ss - 1, bh * ss - 1)], radius=rad * ss, fill=255)
        else:
            mask_draw.rectangle([(0, 0), (bw * ss - 1, bh * ss - 1)], fill=255)
        mask = mask_hi.resize((bw, bh), resample_filter)
        crop = img.crop((x1, y1, x2, y2)).filter(ImageFilter.GaussianBlur(radius=blur_radius))
        img.paste(crop, (x1, y1), mask)
    except Exception:
        pass

    pill_hi = Image.new("RGBA", (bw * ss, bh * ss), (0, 0, 0, 0))
    pill_draw = ImageDraw.Draw(pill_hi)
    if hasattr(pill_draw, "rounded_rectangle"):
        pill_draw.rounded_rectangle(
            [(0, 0), (bw * ss - 1, bh * ss - 1)],
            radius=rad * ss,
            fill=glass_fill,
            outline=glass_outline,
            width=max(1, int(round(outline_w * ss))),
        )
    else:
        pill_draw.rectangle([(0, 0), (bw * ss - 1, bh * ss - 1)], fill=glass_fill)
    pill = pill_hi.resize((bw, bh), resample_filter)
    overlay.alpha_composite(pill, (x1, y1))


def _render_modified_poster_sync(
    img_bytes: bytes, tracker: str, badge_style: str, shape: str = "poster", badge_type: str = "episode"
) -> bytes:
    """CPU-bound Pillow image rendering executed in background worker thread.
    Supports both 2:3 portrait posters and 16:9 landscape posters for Classic & Modern designs.
    """
    img = Image.open(io.BytesIO(img_bytes))
    if img.mode != "RGBA":
        img = img.convert("RGBA")

    w, h = img.size
    aspect_ratio = w / float(h) if h > 0 else 1.0
    is_landscape = (shape == "landscape") or (aspect_ratio >= 1.25)
    resample_filter = Image.Resampling.LANCZOS if hasattr(Image, "Resampling") else Image.LANCZOS

    # When landscape is requested for a portrait poster (e.g. movies without wide fanart),
    # center-crop the poster to 16:9 so it cleanly fills the landscape container without blurred sidebars
    if is_landscape and aspect_ratio < 1.25 and h > 0:
        target_w = max(w, int(h * 16.0 / 9.0))
        target_h = int(target_w * 9.0 / 16.0)
        scale_factor = max(target_w / float(w), target_h / float(h))
        new_w = int(w * scale_factor)
        new_h = int(h * scale_factor)
        img = img.resize((new_w, new_h), resample_filter)
        crop_x = max(0, int((new_w - target_w) / 2))
        crop_y = max(0, int((new_h - target_h) / 2))
        img = img.crop((crop_x, crop_y, crop_x + target_w, crop_y + target_h))
        w, h = img.size
        aspect_ratio = 16.0 / 9.0

    # Ensure a crisp HD minimum canvas for Modern glass pill typography & curves
    if badge_style == "modern" and w > 0 and h > 0:
        if is_landscape and h < 450:
            up = 450.0 / float(h)
            img = img.resize((int(round(w * up)), 450), resample_filter)
            w, h = img.size
        elif not is_landscape and w < 450:
            up = 450.0 / float(w)
            img = img.resize((450, int(round(h * up))), resample_filter)
            w, h = img.size

    if is_landscape:
        # Scale proportionally to height for 16:9 landscape banners (calibrated for widescreen card height in Stremio/Nuvio)
        scale = h / 195.0
    else:
        # Scale proportionally to width for 2:3 portrait posters
        scale = w / 225.0

    overlay = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)

    try:
        font_size_classic = max(14, int(13 * scale)) if is_landscape else max(10, int(12 * scale))
        font = _get_truetype_font(font_size_classic)

        tracker_clean = tracker.replace(" ", "+").replace(",", "+")
        trackers = [t.strip() for t in tracker_clean.split("+") if t.strip()]
        draw_mal = "mal" in trackers or "both" in trackers
        draw_al = "anilist" in trackers or "both" in trackers
        draw_simkl = "simkl" in trackers
        draw_kitsu = "kitsu" in trackers

        assets_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "assets")

        if badge_style == "modern":
            # --- MODERN DESIGN: Anti-Aliased Liquid Glass Capsule Pills & Symmetric Margins ---
            glass_fill = (15, 23, 42, 175) if is_landscape else (15, 23, 42, 160)
            glass_outline = (255, 255, 255, 75)
            text_color = (255, 255, 255, 255)

            if is_landscape:
                font_top_size = max(14, int(13 * scale))
                font_bottom_size = max(12, int(11 * scale))
                pad_x = int(26 * scale)
                pad_y = int(12 * scale)
                margin_y = int(14 * (h / 350.0))
                blur_radius = max(6, int(8 * scale))
                outline_w = max(1.0, 1.2 * (h / 350.0))
            else:
                font_top_size = max(12, int(15 * scale))
                font_bottom_size = max(11, int(14 * scale))
                pad_x = int(28 * scale)
                pad_y = int(14 * scale)
                margin_y = int(12 * scale)
                blur_radius = max(5, int(10 * scale))
                outline_w = max(1.0, 0.75 * scale)

            font_top = _get_truetype_font(font_top_size)
            font_bottom = _get_truetype_font(font_bottom_size)

            # 1. Draw top capsule liquid glass badge ("NEW EPISODE" or "NEWLY RELEASED")
            text_top = "NEWLY RELEASED" if badge_type == "movie" else "NEW EPISODE"
            try:
                left_t, top_t, right_t, bottom_t = font_top.getbbox(text_top)
                tw = right_t - left_t
                th = bottom_t - top_t
            except Exception:
                tw, th = int(110 * scale), int(14 * scale)
                left_t, top_t = 0, 0

            box_w = tw + pad_x
            box_h = th + pad_y
            box_x1 = max(0, int((w - box_w) / 2))
            box_y1 = margin_y
            box_x2 = min(w, int(box_x1 + box_w))
            box_y2 = int(box_y1 + box_h)

            _draw_aa_glass_pill(
                img, overlay, box_x1, box_y1, box_x2, box_y2,
                blur_radius, glass_fill, glass_outline, outline_w, resample_filter,
            )

            tx = (box_x1 + (box_w - tw) / 2) - left_t
            ty = (box_y1 + (box_h - th) / 2) - top_t
            draw.text((tx, ty), text_top, font=font_top, fill=text_color)

            # 2. Bottom Tracker Badge inside matching capsule liquid glass container
            tracker_names = []
            if draw_mal:
                tracker_names.append("MAL")
            if draw_al:
                tracker_names.append("AL")
            if draw_simkl:
                tracker_names.append("Simkl")
            if draw_kitsu:
                tracker_names.append("Kitsu")

            bot_text = " • ".join(tracker_names) if tracker_names else ("NEWLY RELEASED" if badge_type == "movie" else "NEW EPISODE")
            bot_pad_x = pad_x
            bot_pad_y = pad_y

            try:
                left_b, top_b, right_b, bottom_b = font_bottom.getbbox(bot_text)
                btw = right_b - left_b
                bth = bottom_b - top_b
            except Exception:
                btw, bth = int(65 * scale), int(14 * scale)
                left_b, top_b = 0, 0

            if not is_landscape and len(tracker_names) >= 3:
                bot_pad_x = max(12, int(20 * scale))
                bot_pad_y = max(10, int(12 * scale))
                max_bot_w = max(40, int(w - 2 * max(8, int(14 * scale))))
                if btw + bot_pad_x > max_bot_w and btw > 0:
                    target_text_w = max(20, max_bot_w - bot_pad_x)
                    fit_size = max(8, int(font_bottom_size * (target_text_w / float(btw))))
                    while fit_size >= 8:
                        cand_font = _get_truetype_font(fit_size)
                        try:
                            lb, tb, rb, bb = cand_font.getbbox(bot_text)
                            font_bottom = cand_font
                            left_b, top_b, btw, bth = lb, tb, rb - lb, bb - tb
                            if btw + bot_pad_x <= max_bot_w:
                                break
                        except Exception:
                            break
                        fit_size -= 1

            bot_box_w = btw + bot_pad_x
            bot_box_h = bth + bot_pad_y
            bot_box_x1 = max(0, int((w - bot_box_w) / 2))
            bot_box_y1 = max(box_y2 + 4, int(h - bot_box_h - margin_y))
            bot_box_x2 = min(w, int(bot_box_x1 + bot_box_w))
            bot_box_y2 = min(h, int(bot_box_y1 + bot_box_h))

            _draw_aa_glass_pill(
                img, overlay, bot_box_x1, bot_box_y1, bot_box_x2, bot_box_y2,
                blur_radius, glass_fill, glass_outline, outline_w, resample_filter,
            )

            btx = (bot_box_x1 + (bot_box_w - btw) / 2) - left_b
            bty = (bot_box_y1 + (bot_box_h - bth) / 2) - top_b
            draw.text((btx, bty), bot_text, font=font_bottom, fill=text_color)

        else:
            # --- CLASSIC DESIGN: Solid Bottom Bar ---
            if is_landscape:
                bar_h = max(34, int(26 * scale))
                logo_w, logo_h = max(18, int(15 * scale)), max(18, int(15 * scale))
                logo_gap = max(4, int(4 * scale))
            else:
                bar_h = int(35 * scale)
                logo_w, logo_h = max(12, int(16 * scale)), max(12, int(16 * scale))
                logo_gap = max(2, int(4 * scale))

            bar_y = h - bar_h
            draw.rectangle([(0, bar_y), (w, h)], fill=(0, 0, 0, 255))

            text = "NEWLY RELEASED" if badge_type == "movie" else "NEW EPISODE"
            try:
                left, top, right, bottom = font.getbbox(text)
                text_w = right - left
                text_h = bottom - top
            except Exception:
                text_w, text_h = int(90 * scale), int(10 * scale)
                left, top = 0, 0

            text_gap = int(6 * scale)
            logos = []

            if draw_mal:
                p = os.path.join(assets_dir, "mal_logo.png")
                if os.path.exists(p):
                    logos.append(Image.open(p).convert("RGBA").resize((logo_w, logo_h), resample_filter))
            if draw_al:
                p = os.path.join(assets_dir, "anilist_logo.png")
                if os.path.exists(p):
                    logos.append(Image.open(p).convert("RGBA").resize((logo_w, logo_h), resample_filter))
            if draw_simkl:
                p = os.path.join(assets_dir, "simkl_logo.png")
                if os.path.exists(p):
                    logos.append(Image.open(p).convert("RGBA").resize((logo_w, logo_h), resample_filter))
            if draw_kitsu:
                p = os.path.join(assets_dir, "kitsu_logo.png")
                if os.path.exists(p):
                    logos.append(Image.open(p).convert("RGBA").resize((logo_w, logo_h), resample_filter))

            total_logos_w = len(logos) * logo_w + (len(logos) - 1) * logo_gap if logos else 0
            total_w = total_logos_w + text_gap + text_w if total_logos_w > 0 else text_w
            block_x = (w - total_w) / 2
            bar_center_y = bar_y + bar_h / 2

            curr_x = block_x
            for logo in logos:
                overlay.paste(logo, (int(curr_x), int(bar_center_y - logo_h / 2)), logo)
                curr_x += logo_w + logo_gap

            text_x = block_x + total_logos_w + text_gap if total_logos_w > 0 else block_x
            tx = text_x - left
            ty = bar_center_y - text_h / 2 - top
            draw.text((tx, ty), text, font=font, fill=(255, 255, 255, 255))

        # Composite and convert onto dark card background to eliminate transparency artifacts
        combined = Image.alpha_composite(img, overlay)
        bg = Image.new("RGBA", combined.size, (15, 23, 42, 255))
        final_img = Image.alpha_composite(bg, combined).convert("RGB")

    except Exception as ex:
        logger.error("Failed to dynamically draw overlay: %s. Falling back to solid white bar.", type(ex).__name__)
        fall_h = max(26, int(35 * scale))
        draw.rectangle([(0, int(h - fall_h)), (w, h)], fill=(255, 255, 255, 255))
        combined = Image.alpha_composite(img, overlay)
        bg = Image.new("RGBA", combined.size, (15, 23, 42, 255))
        final_img = Image.alpha_composite(bg, combined).convert("RGB")

    # Output modified image as JPEG with 4:4:4 full chroma at quality 92
    output = io.BytesIO()
    final_img.save(output, format="JPEG", quality=92, subsampling=0)
    output.seek(0)
    return output.read()


def _render_framed_background_sync(img_bytes: bytes) -> bytes | None:
    """Center-frames wide banner into 16:9 1920x1080 canvas with blurred ambient padding.
    Returns None if already standard landscape (aspect_ratio <= 2.0).
    """
    banner_img = Image.open(io.BytesIO(img_bytes)).convert("RGB")
    bw, bh = banner_img.size
    aspect_ratio = bw / float(bh) if bh > 0 else 1.0

    if aspect_ratio <= 2.0:
        return None

    target_w, target_h = 1920, 1080

    # Create ambient blurred background by resizing banner to fill canvas and applying heavy blur
    bg_scale = max(target_w / float(bw), target_h / float(bh))
    bg_w, bg_h = int(bw * bg_scale), int(bh * bg_scale)
    bg_resized = banner_img.resize((bg_w, bg_h), Image.Resampling.BILINEAR)
    bg_crop_x = (bg_w - target_w) // 2
    bg_crop_y = (bg_h - target_h) // 2
    bg_canvas = bg_resized.crop((bg_crop_x, bg_crop_y, bg_crop_x + target_w, bg_crop_y + target_h))
    blurred_bg = bg_canvas.filter(ImageFilter.GaussianBlur(radius=30))

    # Scale banner to fit target canvas while preserving 100% of character details
    fg_scale = min(target_w / float(bw), target_h / float(bh))
    new_w = int(bw * fg_scale)
    new_h = int(bh * fg_scale)
    scaled_banner = banner_img.resize((new_w, new_h), Image.Resampling.LANCZOS)

    # Paste centered horizontally and vertically onto blurred ambient backdrop
    offset_x = (target_w - new_w) // 2
    offset_y = (target_h - new_h) // 2
    blurred_bg.paste(scaled_banner, (offset_x, offset_y))

    output = io.BytesIO()
    blurred_bg.save(output, format="JPEG", quality=90)
    output.seek(0)
    return output.read()


@poster_bp.route("/<user_id>/poster/<string:media_id>.jpg")
@rate_limit(limit=300, period_seconds=60)
async def serve_modified_poster(user_id: str, media_id: str):
    """
    Serve a modified poster with a Premium Accent Overlay indicator if a new episode has aired.
    """
    if not is_valid_user_id(user_id):
        return "Invalid user ID", 400

    original_url = request.args.get("url")
    if not original_url or not is_trusted_url(original_url):
        return abort(400)

    badge = request.args.get("badge")
    if badge not in ("new", "new_movie"):
        # Redirect directly if not flagging a new episode or movie to bypass processing completely
        return redirect(original_url)

    badge_type = request.args.get("badge_type", "movie" if badge == "new_movie" else "episode").lower()

    try:
        # Fetch original poster image using pooled client
        client = get_client()
        resp = await client.get(original_url, timeout=8, follow_redirects=True)
        if resp.status_code != 200:
            logger.warning("Failed to fetch original poster from CDN (status %s)", resp.status_code)
            return redirect(original_url)

        # Validate final URL destination after redirects to prevent SSRF
        if not is_trusted_url(str(resp.url)):
            logger.warning("Poster redirected to untrusted destination")
            return redirect(original_url)

        if len(resp.content) > 10 * 1024 * 1024:
            logger.warning("Poster image from CDN exceeds 10MB limit (%d bytes)", len(resp.content))
            return redirect(original_url)

        tracker = request.args.get("tracker", "").lower()
        badge_style = request.args.get("style", "modern").lower()
        shape = request.args.get("shape", "poster").lower()

        # Offload CPU-bound Pillow transformation to worker thread
        jpeg_bytes = await asyncio.to_thread(_render_modified_poster_sync, resp.content, tracker, badge_style, shape, badge_type)

        response = Response(jpeg_bytes, mimetype="image/jpeg")
        # Aggressive caching to minimize server workload (1 week cache)
        response.headers["Cache-Control"] = "public, max-age=604800"
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    except Exception as e:
        logger.error("Poster fetch or overlay failed: %s", type(e).__name__)
        return redirect(original_url)


@poster_bp.route("/<user_id>/background/<string:media_id>.jpg")
@rate_limit(limit=120, period_seconds=60)
async def serve_framed_background(user_id: str, media_id: str):
    """
    Process wide header banners (e.g. from AniList) into a native 16:9 1920x1080 canvas.
    Center-frames the banner and fills top/bottom with a blurred background palette
    so no characters or details get cut off by client-side cropping.
    """
    if not is_valid_user_id(user_id):
        return "Invalid user ID", 400

    original_url = request.args.get("url")
    if not original_url or not is_trusted_url(original_url):
        return abort(400)

    try:
        client = get_client()
        resp = await client.get(original_url, timeout=10, follow_redirects=True)
        if resp.status_code != 200:
            return redirect(original_url)

        # Validate final URL destination after redirects to prevent SSRF
        if not is_trusted_url(str(resp.url)):
            logger.warning("Background redirected to untrusted destination")
            return redirect(original_url)

        if len(resp.content) > 10 * 1024 * 1024:
            logger.warning("Background image from CDN exceeds 10MB limit (%d bytes)", len(resp.content))
            return redirect(original_url)

        # Offload CPU-bound Pillow transformation to worker thread
        jpeg_bytes = await asyncio.to_thread(_render_framed_background_sync, resp.content)
        if jpeg_bytes is None:
            # If already a standard landscape image (aspect ratio <= 2.0), serve directly
            return redirect(original_url)

        response = Response(jpeg_bytes, mimetype="image/jpeg")
        response.headers["Cache-Control"] = "public, max-age=604800"
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    except Exception as e:
        logger.error("Background fetch or framing failed: %s", type(e).__name__)
        return redirect(original_url)


@poster_bp.route("/blur/thumb.jpg")
@rate_limit(limit=300, period_seconds=60)
async def serve_blurred_thumbnail():
    """Fetch, downscale, blur, and return an episode thumbnail after verifying HMAC signature."""
    original_url = request.args.get("url") or ""
    sig = request.args.get("sig") or ""
    if not verify_blur_signature(original_url, sig):
        return "Forbidden", 403
    if not original_url or not is_trusted_url(original_url):
        return "Not Found", 404

    try:
        client = get_client()
        current_url = original_url
        raw_bytes = None
        for hop in range(MAX_BLUR_REDIRECTS + 1):
            if not is_trusted_url(current_url):
                return "Not Found", 404
            async with client.stream(
                "GET", current_url, follow_redirects=False, timeout=8,
                headers={"Accept-Encoding": "identity"},
            ) as resp:
                if resp.status_code in (301, 302, 303, 307, 308):
                    if hop >= MAX_BLUR_REDIRECTS:
                        return "Not Found", 404
                    location = resp.headers.get("location") or resp.headers.get("Location")
                    if not location:
                        return "Not Found", 404
                    next_url = urllib.parse.urljoin(current_url, location)
                    if not is_trusted_url(next_url):
                        return "Not Found", 404
                    current_url = next_url
                    continue
                if resp.status_code != 200:
                    return "Not Found", 404
                # Count bytes as received: a compressed body could expand past the cap
                # before a decoded-chunk check runs, so only accept unencoded bodies.
                encoding = (resp.headers.get("content-encoding") or "identity").strip().lower()
                if encoding not in ("", "identity"):
                    return "Not Found", 404

                chunks = []
                total = 0
                async for chunk in resp.aiter_raw():
                    total += len(chunk)
                    if total > MAX_BLUR_IMAGE_BYTES:
                        return "Not Found", 404
                    chunks.append(chunk)
                raw_bytes = b"".join(chunks)
                break

        if not raw_bytes:
            return "Not Found", 404

        jpeg_bytes = await asyncio.to_thread(render_blurred_thumbnail, raw_bytes)
        response = Response(jpeg_bytes, mimetype="image/jpeg")
        response.headers["Cache-Control"] = "public, max-age=2592000"
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response
    except Exception as e:
        logger.warning("Thumbnail blur failed: %s", type(e).__name__)
        return "Not Found", 404

