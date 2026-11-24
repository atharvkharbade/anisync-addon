"""Canonical AniSync installation URL and ownership matching."""
from urllib.parse import urlsplit

from app.api.kitsu import origin
from config import Config


def manifest_url(user: dict) -> str:
    key = user.get("manifest_token") or user["uid"]
    return f"{Config.PROTOCOL}://{Config.REDIRECT_URL}/{key}/manifest.json"


def owns_manifest_url(value, user: dict, *, stremio_scheme: bool = False, include_legacy_uid: bool = False) -> bool:
    if not isinstance(value, str) or not value or not value.isascii() or any(ord(c) < 33 for c in value):
        return False
    if stremio_scheme and value.startswith("stremio://"):
        value = f"{Config.PROTOCOL}://" + value.removeprefix("stremio://")
    try:
        parts = urlsplit(value)
        if parts.username is not None or parts.query or parts.fragment or "?" in value or "#" in value:
            return False
        hosts = (Config.REDIRECT_URL, *Config.ADDON_LEGACY_HOSTS)
        allowed = {origin(f"{Config.PROTOCOL}://{host}") for host in hosts}
        supplied = origin(value)
        if supplied is None or supplied not in allowed:
            return False
    except ValueError:
        return False
    current = user.get("manifest_token")
    keys = {current} if current else set()
    if not current or user.get("allow_legacy_uid", False) or include_legacy_uid:
        keys.add(str(user["uid"]))
    return any(parts.path == f"/{key}/manifest.json" for key in keys)
