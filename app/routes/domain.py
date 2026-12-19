from urllib.parse import quote, quote_from_bytes

from quart import current_app, redirect, render_template, request
from werkzeug.exceptions import HTTPException, MethodNotAllowed

from app.api.kitsu import origin
from app.lib.notices import LEGACY_BROWSER_WRITE, RESTART_SIGN_IN
from config import Config

_BROWSER_BLUEPRINTS = {"auth", "ui"}
_CALLBACKS = {
    "auth.mal_callback", "auth.anilist_callback", "auth.anilist_save", "auth.simkl_callback", "auth.stremio_callback",
}


def _endpoint():
    if request.endpoint or not isinstance(request.routing_exception, MethodNotAllowed):
        return request.endpoint
    try:
        endpoint, _ = current_app.create_url_adapter(request).match(method="GET")
        return endpoint
    except HTTPException:
        return None


async def redirect_legacy_browser():
    canonical = f"{Config.PROTOCOL}://{Config.REDIRECT_URL}"
    incoming = origin(f"{Config.PROTOCOL}://{request.host}")
    legacy = {origin(f"{Config.PROTOCOL}://{host}") for host in Config.ADDON_LEGACY_HOSTS}
    if incoming is None or incoming == origin(canonical) or incoming not in legacy:
        return None

    endpoint = _endpoint()
    if endpoint in (None, "ui.health"):
        return None
    if endpoint != "static" and endpoint.partition(".")[0] not in _BROWSER_BLUEPRINTS:
        return None

    headers = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}
    if endpoint in _CALLBACKS:
        return await render_template("domain_restart.html", message=RESTART_SIGN_IN, canonical=canonical), 400, headers
    if request.method not in ("GET", "HEAD"):
        return LEGACY_BROWSER_WRITE, 400, headers

    raw_path = request.scope.get("raw_path")
    path = quote_from_bytes(raw_path, safe="/%:@!$&'()*+,;=") if raw_path else quote(request.path, safe="/:@!$&'()*+,;=")
    query = quote_from_bytes(request.query_string, safe="/?%:@!$&'()*+,;=")
    response = redirect(canonical + path + (f"?{query}" if query else ""), code=308)
    response.headers.update(headers)
    return response
