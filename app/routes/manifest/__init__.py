from quart import Blueprint

from app.routes.install_access import add_reinstall_notice, resolve_install
from app.routes.utils import is_valid_user_id, rate_limit, respond_with

from .assets import (
    handle_apple_touch_icon,
    handle_favicon_ico,
    handle_logo_png,
    handle_logo_svg,
    handle_serve_asset,
    save_logo_to_path,
)
from .builder import MANIFEST, build_base_manifest, build_user_manifest
from .catalogs import CATALOGS, filter_user_catalogs

manifest_bp = Blueprint("manifest", __name__)


@manifest_bp.route("/logo.png")
@rate_limit(limit=60, period_seconds=60)
async def logo_png():
    return await handle_logo_png()


@manifest_bp.route("/favicon.ico")
@manifest_bp.route("/<user_id>/favicon.ico")
@rate_limit(limit=60, period_seconds=60)
async def favicon_ico(user_id: str | None = None):
    return await handle_favicon_ico()


@manifest_bp.route("/apple-touch-icon.png")
@manifest_bp.route("/apple-touch-icon-precomposed.png")
@manifest_bp.route("/apple-icon.png")
@manifest_bp.route("/favicon-32x32.png")
@manifest_bp.route("/favicon-16x16.png")
@rate_limit(limit=60, period_seconds=60)
async def apple_touch_icon():
    return await handle_apple_touch_icon()


@manifest_bp.route("/assets/<filename>")
async def serve_asset(filename: str):
    return await handle_serve_asset(filename)


@manifest_bp.route("/logo.svg")
@rate_limit(limit=60, period_seconds=60)
async def logo_svg():
    return await handle_logo_svg()


@manifest_bp.route("/manifest.json")
@rate_limit(limit=60, period_seconds=60)
async def base_manifest():
    unconfigured = build_base_manifest()
    resp = await respond_with(unconfigured)
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    resp.headers["Pragma"] = "no-cache"
    resp.headers["Expires"] = "0"
    return resp


@manifest_bp.route("/<user_id>/manifest.json")
@rate_limit(limit=60, period_seconds=60)
async def user_manifest(user_id: str):
    if not is_valid_user_id(user_id):
        unconfigured = build_base_manifest()
        resp = await respond_with(unconfigured)
        resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        resp.headers["Pragma"] = "no-cache"
        resp.headers["Expires"] = "0"
        return resp

    access = resolve_install(user_id)
    if not access:
        unconfigured = build_base_manifest()
        resp = await respond_with(unconfigured)
        resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        resp.headers["Pragma"] = "no-cache"
        resp.headers["Expires"] = "0"
        return resp

    if access.notice_only:
        manifest_data = add_reinstall_notice(MANIFEST, notice_only=True)
    else:
        manifest_data = build_user_manifest(user_id, access.user)
        if access.legacy:
            manifest_data = add_reinstall_notice(manifest_data, notice_only=False)
    resp = await respond_with(manifest_data)
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    resp.headers["Pragma"] = "no-cache"
    resp.headers["Expires"] = "0"
    return resp


__all__ = [
    "manifest_bp",
    "CATALOGS",
    "MANIFEST",
    "save_logo_to_path",
    "logo_png",
    "favicon_ico",
    "serve_asset",
    "logo_svg",
    "base_manifest",
    "user_manifest",
    "filter_user_catalogs",
    "build_base_manifest",
    "build_user_manifest",
]
