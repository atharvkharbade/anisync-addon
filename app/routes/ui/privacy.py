from quart import jsonify, render_template

from app.lib.log import describe_logging_policy

from .blueprint import ui_bp

_CACHE_HEADERS = {"Cache-Control": "public, max-age=300"}


@ui_bp.get("/privacy")
async def privacy_page():
    return await render_template("privacy.html", policy=describe_logging_policy()), 200, _CACHE_HEADERS


@ui_bp.get("/privacy.json")
async def privacy_json():
    return jsonify(describe_logging_policy()), 200, _CACHE_HEADERS
