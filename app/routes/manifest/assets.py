import os
from quart import Response, send_file


def save_logo_to_path(path: str):
    """Ensure logo asset exists at path by copying master asset if available."""
    import shutil

    curr_dir = os.path.dirname(os.path.abspath(__file__))
    candidates = [
        os.path.join(curr_dir, "..", "..", "docs", "images", "logo.png"),
        os.path.join(curr_dir, "..", "assets", "logo.png"),
    ]
    for cand in candidates:
        cand_abs = os.path.abspath(cand)
        if os.path.exists(cand_abs) and cand_abs != os.path.abspath(path):
            shutil.copyfile(cand_abs, path)
            return



async def handle_logo_png():
    curr_dir = os.path.dirname(os.path.abspath(__file__))
    # Check project assets directory (located at src-repo/assets/logo.png)
    base_dir = os.path.dirname(os.path.dirname(curr_dir))
    logo_path = os.path.join(base_dir, "assets", "logo.png")

    if os.path.exists(logo_path):
        response = await send_file(logo_path, mimetype="image/png")
        response.headers["Cache-Control"] = "no-cache, must-revalidate"
        return response

    # On-demand generation fallback if missing
    try:
        os.makedirs(os.path.dirname(logo_path), exist_ok=True)
        save_logo_to_path(logo_path)
        response = await send_file(logo_path, mimetype="image/png")
        response.headers["Cache-Control"] = "no-cache, must-revalidate"
        return response
    except Exception:
        return "Logo not found", 404


async def handle_favicon_ico():
    curr_dir = os.path.dirname(os.path.abspath(__file__))
    base_dir = os.path.dirname(os.path.dirname(curr_dir))
    ico_path = os.path.join(base_dir, "assets", "favicon.ico")
    if os.path.exists(ico_path):
        response = await send_file(ico_path, mimetype="image/x-icon")
        response.headers["Cache-Control"] = "no-cache, must-revalidate"
        return response
    return await handle_logo_png()


async def handle_apple_touch_icon():
    curr_dir = os.path.dirname(os.path.abspath(__file__))
    base_dir = os.path.dirname(os.path.dirname(curr_dir))
    icon_path = os.path.join(base_dir, "assets", "apple-touch-icon.png")
    if os.path.exists(icon_path):
        response = await send_file(icon_path, mimetype="image/png")
        response.headers["Cache-Control"] = "no-cache, must-revalidate"
        return response
    return await handle_favicon_ico()


async def handle_serve_asset(filename: str):
    # Sanitize filename: prevent path traversal attacks (BUG #64)
    safe_filename = os.path.basename(filename)
    if safe_filename != filename or ".." in filename or "/" in filename or "\\" in filename:
        return "Asset not found", 404

    curr_dir = os.path.dirname(os.path.abspath(__file__))
    candidates = [
        os.path.join(curr_dir, "..", "assets", safe_filename),
        os.path.join(curr_dir, "..", "..", "assets", safe_filename),
        os.path.join(curr_dir, "..", "..", "..", "assets", safe_filename),
    ]
    for asset_path in candidates:
        abs_path = os.path.abspath(asset_path)
        # Verify the resolved path stays within an assets directory
        if os.path.exists(abs_path) and os.path.basename(os.path.dirname(abs_path)) == "assets":
            mimetype = (
                "image/svg+xml"
                if safe_filename.endswith(".svg")
                else ("image/png" if safe_filename.endswith(".png") else "image/jpeg")
            )
            response = await send_file(abs_path, mimetype=mimetype)
            response.headers["Cache-Control"] = "no-cache, must-revalidate"
            return response
    return "Asset not found", 404


async def handle_logo_svg():
    curr_dir = os.path.dirname(os.path.abspath(__file__))
    base_dir = os.path.dirname(os.path.dirname(curr_dir))
    svg_path = os.path.join(base_dir, "assets", "logo.svg")
    if os.path.exists(svg_path):
        response = await send_file(svg_path, mimetype="image/svg+xml")
        response.headers["Cache-Control"] = "no-cache, must-revalidate"
        return response

    svg_content = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 512 512">
  <defs><linearGradient id="g" x1="256" y1="48" x2="256" y2="464" gradientUnits="userSpaceOnUse">
    <stop offset="0" stop-color="#22e4f5"/><stop offset="1" stop-color="#0062ff"/></linearGradient></defs>
  <path d="M64.0 464.0 L148.0 464.0 L298.0 139.0 L256.0 48.0 Z" fill="url(#g)" fill-rule="evenodd"/>
  <path d="M311.0 167.2 L448.0 464.0 L364.0 464.0 L328.0 386.0 L210.0 386.0 Z M269.0 258.2 L304.0 334.0 L234.0 334.0 Z" fill="url(#g)" fill-rule="evenodd"/>
</svg>"""
    return Response(svg_content, mimetype="image/svg+xml")

