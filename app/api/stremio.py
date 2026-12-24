"""Stremio account and profile API."""
import zlib
from base64 import b64decode
from binascii import Error as Base64Error
from dataclasses import dataclass
from typing import NamedTuple

import httpx

from app.services.http import get_client

BASE_URL = "https://api.strem.io"
TIMEOUT = httpx.Timeout(7, connect=4, pool=2)


class StremioError(Exception):
    """``code`` is a short fixed word for the logs. It never holds anything Stremio sent."""

    def __init__(self, code: str = ""):
        super().__init__(code)
        self.code = code


class InvalidKey(StremioError):
    pass


class SignInRejected(StremioError):
    pass


@dataclass(frozen=True)
class Profile:
    id: str
    name: str
    has_pin: bool
    can_manage_addons: bool
    primary: bool


class AddonCollection(NamedTuple):
    addons: list[dict]
    last_modified: str | int | None


class LibraryList(NamedTuple):
    modified: dict[str, int]
    # Ids Stremio lists more than once.
    repeated: set[str]


def error_reason(error: Exception) -> str:
    """Name an error for the logs, with the failed Stremio check when there is one."""
    code = error.code if isinstance(error, StremioError) else ""
    return f"error:{type(error).__name__}" + (f":{code}" if code else "")


def _invalid_key(status: int, error) -> bool:
    message = error.get("message", "") if isinstance(error, dict) else error
    message = str(message or "").casefold().strip()
    return status not in (408, 429) and status < 500 and (status == 401 or any(
        phrase in message
        for phrase in ("invalid authkey", "invalid auth key", "invalid auth token", "expired authkey", "authkey is invalid")
    ) or (
        isinstance(error, dict) and error.get("code") in (1, 40) and message == "session does not exist"
    ))


async def _post(path: str, payload: dict):
    try:
        response = await get_client().post(
            f"{BASE_URL}/api/{path}", json=payload, timeout=TIMEOUT, follow_redirects=False,
        )
        try:
            body = response.json()
        except ValueError:
            body = None
    except httpx.HTTPError:
        raise StremioError("network") from None
    error = body.get("error") if isinstance(body, dict) else None
    if "authKey" in payload and _invalid_key(response.status_code, error):
        raise InvalidKey()
    wrong_password = path == "login" and isinstance(body, dict) and (
        body.get("wrongPass") is True or ("result" not in body and body.get("code") == 3)
    )
    if response.status_code not in (408, 429) and response.status_code < 500 and (
        error or wrong_password or response.status_code in (400, 401, 403)
    ):
        raise SignInRejected()
    if not response.is_success:
        raise StremioError(f"http_{response.status_code}")
    if not isinstance(body, dict) or "result" not in body:
        raise StremioError("no_result")
    return body["result"]


async def login(email: str, password: str) -> str:
    result = await _post("login", {"type": "Login", "email": email, "password": password, "facebook": False})
    key = result.get("authKey") if isinstance(result, dict) else None
    if not isinstance(key, str) or not key:
        raise StremioError()
    return key


def account_identity(user: dict) -> tuple[str, str | None]:
    # Unverified for Premium: a secondary key uses parent_id plus the profile's _id.
    account, profile = (user.get("parent_id") or user.get("_id")), user.get("_id")
    if not isinstance(account, str) or not account or not isinstance(profile, str) or not profile:
        raise StremioError()
    return account, profile if user.get("parent_id") else None


async def get_user(key: str) -> dict:
    result = await _post("getUser", {"type": "GetUser", "authKey": key})
    if not isinstance(result, dict):
        raise StremioError()
    account_identity(result)
    return result


def profiles(user: dict) -> list[Profile]:
    account, scope = account_identity(user)
    prefs = user.get("premiumPrefs") or {}
    if not isinstance(prefs, dict):
        raise StremioError()
    entries = prefs.get("userProfiles") or []
    if isinstance(entries, dict):
        entries = [{"_id": key, **item} for key, item in entries.items() if isinstance(item, dict)]
    if not isinstance(entries, list):
        raise StremioError()
    result = {}
    for item in entries:
        if not isinstance(item, dict):
            continue
        profile_id = item.get("_id") or item.get("id") or item.get("profileId")
        if not isinstance(profile_id, str) or not profile_id:
            continue
        primary = not scope and (profile_id == account or item.get("isMaster") is True)
        result[profile_id] = Profile(
            profile_id, str(item.get("name") or ("Primary profile" if primary else "Profile"))[:120],
            bool(item.get("hasPin")), primary or item.get("canManageAddons") is True, primary,
        )
    if scope and scope not in result:
        result[scope] = Profile(scope, str(user.get("name") or "Profile")[:120], False, False, False)
    if scope:
        return [result[scope]]
    if len(result) <= 1:
        main = next(iter(result.values()), None)
        return [Profile(main.id, main.name, main.has_pin, True, True) if main else
                Profile(account, "Primary profile", False, True, True)]
    return sorted(result.values(), key=lambda profile: not profile.primary)


def _profile_key(result) -> str | None:
    if isinstance(result, str):
        return result or None
    if isinstance(result, dict):
        user = result.get("user")
        for item in (result, user):
            if isinstance(item, dict):
                key = item.get("authKey") or item.get("auth_key")
                if isinstance(key, str) and key:
                    return key
    return None


async def authenticate_profile(key: str, profile_id: str, pin: str | None = None) -> str:
    # Unverified for Premium: use Watchly's fallback only after successful authentication without a key.
    payload = {"authKey": key, "profileId": profile_id}
    result = await _post("premiumPrefs/authenticateProfile", {
        "type": "AuthenticateProfile", **payload, **({"pin": pin} if pin else {}),
    })
    selected_key = _profile_key(result)
    if not selected_key:
        selected_key = _profile_key(await _post("premiumPrefs/setProfile", {"type": "SetProfile", **payload}))
    if not selected_key:
        raise StremioError()
    return selected_key


async def logout(key: str) -> None:
    # Unverified: whether logout revokes the issued key in isolation.
    await _post("logout", {"type": "Logout", "authKey": key})


async def addon_collection_get(key: str) -> AddonCollection:
    # Compare the stored manifests. update:true would refresh the response's manifests.
    result = await _post("addonCollectionGet", {"type": "AddonCollectionGet", "authKey": key, "update": False})
    addons = result.get("addons") if isinstance(result, dict) else None
    if not isinstance(addons, list) or any(not isinstance(item, dict) for item in addons):
        raise StremioError("addons_shape")
    last_modified = result.get("lastModified")
    if last_modified is not None and type(last_modified) not in (str, int):
        raise StremioError("addons_shape")
    return AddonCollection(addons, last_modified)


async def addon_collection_set(key: str, addons: list[dict]) -> None:
    result = await _post("addonCollectionSet", {"type": "AddonCollectionSet", "authKey": key, "addons": addons})
    if not isinstance(result, dict) or result.get("success") is not True:
        raise StremioError("addons_not_saved")


async def datastore_get_library(key: str, *, ids: list[str] | None = None) -> list[dict]:
    # Unverified for large libraries: whether all:true has a hidden cap.
    body = {"authKey": key, "collection": "libraryItem", "all": ids is None}
    if ids is not None:
        if not ids:
            return []
        body["ids"] = ids
    result = await _post("datastoreGet", body)
    if not isinstance(result, list) or any(not isinstance(item, dict) for item in result):
        raise StremioError("library_shape")
    return result


async def datastore_meta_library(key: str) -> LibraryList:
    result = await _post("datastoreMeta", {"authKey": key, "collection": "libraryItem"})
    if not isinstance(result, list):
        raise StremioError("library_list_shape")
    modified: dict[str, int] = {}
    repeated = set()
    for pair in result:
        if (
            not isinstance(pair, list) or len(pair) != 2 or not isinstance(pair[0], str)
            or not pair[0] or type(pair[1]) is not int or pair[1] < 0
        ):
            raise StremioError("library_list_shape")
        if pair[0] in modified:
            repeated.add(pair[0])
        modified[pair[0]] = max(pair[1], modified.get(pair[0], 0))
    return LibraryList(modified, repeated)


async def datastore_put_library(key: str, items: list[dict]) -> None:
    result = await _post("datastorePut", {"authKey": key, "collection": "libraryItem", "changes": items})
    if not isinstance(result, dict) or result.get("success") is not True:
        raise StremioError("library_not_saved")


def has_watched_video(value) -> bool:
    """Check whether the watched bitfield records any video."""
    if not isinstance(value, str) or len(value) > 65536:
        return False
    parts = value.rsplit(":", 2)
    if len(parts) != 3:
        return False
    video_id, anchor, encoded = parts
    if not video_id or not anchor.isascii() or not anchor.isdecimal():
        return False
    # The middle field locates the anchor video. Only set bits record a watch.
    try:
        decoder = zlib.decompressobj()
        bits = decoder.decompress(b64decode(encoded, validate=True), 32768)
    except (Base64Error, zlib.error):
        return False
    return decoder.eof and any(bits)
