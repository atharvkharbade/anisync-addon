"""Canonical AniSync installation URL and ownership matching."""
import re
from urllib.parse import urlsplit

from app.api.kitsu import origin
from config import Config


def manifest_url(user: dict) -> str:
    key = user.get("manifest_token") or user["uid"]
    return f"{Config.PROTOCOL}://{Config.REDIRECT_URL}/{key}/manifest.json"


def meta_request_manifest_url(user: dict, user_id_segment: str, request_host: str | None) -> str:
    """Return the install's manifest URL for the current request host if it is an allowed host."""
    if isinstance(request_host, str) and request_host and user_id_segment:
        hosts = (Config.REDIRECT_URL, *Config.ADDON_LEGACY_HOSTS)
        allowed = {origin(f"{Config.PROTOCOL}://{host}") for host in hosts}
        candidate = f"{Config.PROTOCOL}://{request_host}/{user_id_segment}/manifest.json"
        if origin(candidate) in allowed and addon_url_key(candidate):
            return candidate
    if user_id_segment:
        # Keep the segment this request was authorized with: falling back to manifest_url() would put the
        # current install token into a response that a legacy uid URL can request.
        canonical = f"{Config.PROTOCOL}://{Config.REDIRECT_URL}/{user_id_segment}/manifest.json"
        if addon_url_key(canonical):
            return canonical
    return manifest_url(user)


def addon_url_key(value, *, stremio_scheme: bool = False) -> str | None:
    if not isinstance(value, str) or not value or not value.isascii() or any(ord(c) < 33 for c in value):
        return None
    if stremio_scheme and value.startswith("stremio://"):
        value = f"{Config.PROTOCOL}://" + value.removeprefix("stremio://")
    try:
        parts = urlsplit(value)
        if parts.username is not None or parts.query or parts.fragment or "?" in value or "#" in value:
            return None
        hosts = (Config.REDIRECT_URL, *Config.ADDON_LEGACY_HOSTS)
        allowed = {origin(f"{Config.PROTOCOL}://{host}") for host in hosts}
        supplied = origin(value)
        if supplied is None or supplied not in allowed:
            return None
    except ValueError:
        return None
    match = re.fullmatch(r"/([A-Za-z0-9_-]{3,64})/manifest[.]json", parts.path)
    return match[1] if match else None


def owns_manifest_url(value, user: dict, *, stremio_scheme: bool = False, include_legacy_uid: bool = False) -> bool:
    key = addon_url_key(value, stremio_scheme=stremio_scheme)
    current = user.get("manifest_token")
    keys = {current} if current else set()
    if (not current or user.get("allow_legacy_uid", False) or include_legacy_uid) and user.get("uid"):
        keys.add(str(user["uid"]))
    return key in keys
