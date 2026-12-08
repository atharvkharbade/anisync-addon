import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from urllib.parse import urldefrag, urljoin, urlsplit

import httpx

from app.lib.log import get_logger
from app.services.http import get_client
from config import Config

logger = get_logger("auth")
JSON_API = "application/vnd.api+json"
ENTRY_TYPE = "libraryEntries"
ENTRY_FIELDS = (
    "status",
    "progress",
    "reconsuming",
    "reconsumeCount",
    "startedAt",
    "finishedAt",
    "progressedAt",
    "updatedAt",
    "ratingTwenty",
)
ANIME_FIELDS = ("canonicalTitle", "titles", "posterImage", "episodeCount", "subtype", "startDate", "ageRating")
LIBRARY_FIELDS = {
    "include": "anime",
    "fields[libraryEntries]": ",".join((*ENTRY_FIELDS, "anime")),
    "fields[anime]": ",".join(ANIME_FIELDS),
}
OAUTH_ERRORS = {"invalid_grant", "invalid_client", "invalid_request", "unsupported_grant_type", "invalid_scope"}


class KitsuAPIError(Exception):
    def __init__(self, status: int | None = None):
        self.status = status
        super().__init__(f"Kitsu API HTTP {status}" if status else "Kitsu API request failed")


class KitsuTokenInvalidError(KitsuAPIError):
    pass


class KitsuDuplicateEntryError(KitsuAPIError):
    pass


class KitsuOAuthError(KitsuAPIError):
    def __init__(self, code: str, status: int | None = None):
        self.code = code
        super().__init__(status)


@dataclass(frozen=True)
class LibraryResult:
    entries: list[dict]
    complete: bool


def origin(url: str) -> tuple[str, str, int] | None:
    try:
        parts = urlsplit(url)
        if parts.scheme in ("http", "https") and parts.hostname and parts.username is None:
            port = parts.port
            return parts.scheme, parts.hostname, port if port is not None else (443 if parts.scheme == "https" else 80)
    except ValueError:
        pass
    return None


def grant_fields(data: dict, old_refresh_token: str | None = None) -> dict:
    access = data.get("access_token")
    refresh_token = data.get("refresh_token") or old_refresh_token
    if not isinstance(access, str) or not access or not isinstance(refresh_token, str) or not refresh_token:
        raise KitsuOAuthError("malformed_response")
    try:
        created = (
            datetime.fromtimestamp(float(data["created_at"]), UTC)
            if data.get("created_at") is not None
            else datetime.now(UTC)
        )
        lifetime = int(data["expires_in"])
        expires_at = created + timedelta(seconds=lifetime)
        if lifetime > 0:
            return {
                "access_token": access,
                "refresh_token": refresh_token,
                "expires_at": expires_at.replace(tzinfo=None),
            }
    except (KeyError, TypeError, ValueError, OverflowError, OSError):
        pass
    raise KitsuOAuthError("malformed_response")


async def _token_request(data: dict, *, client=None, revoke: bool = False) -> dict:
    url = urljoin(Config.KITSU_OAUTH_URL, "revoke") if revoke else Config.KITSU_OAUTH_URL
    body = {**data, "client_id": Config.KITSU_CLIENT_ID, "client_secret": Config.KITSU_CLIENT_SECRET}
    try:
        response = await (client or get_client()).post(
            url,
            data=body,
            headers={"Accept": "application/json"},
            timeout=5.0 if revoke else 8.0,
        )
    except Exception:
        response = None
    if response is None:
        raise KitsuOAuthError("transport")
    status = response.status_code
    if revoke and 200 <= status < 300:
        return {}
    try:
        payload = response.json()
    except (ValueError, TypeError):
        payload = None
    if status == 200 and isinstance(payload, dict):
        return payload
    code = payload.get("error") if isinstance(payload, dict) else None
    if not isinstance(code, str) or code not in OAUTH_ERRORS:
        code = "malformed_response" if status == 200 else "http_error"
    raise KitsuOAuthError(code, status)


async def password_login(username: str, password: str, *, client=None) -> dict:
    return await _token_request({"grant_type": "password", "username": username, "password": password}, client=client)


async def refresh(refresh_token: str, *, client=None) -> dict:
    return await _token_request({"grant_type": "refresh_token", "refresh_token": refresh_token}, client=client)


async def revoke(refresh_token: str) -> None:
    await _token_request({"token": refresh_token, "token_type_hint": "refresh_token"}, revoke=True)


def _duplicate_entry(response: httpx.Response) -> bool:
    try:
        errors = response.json().get("errors") or []
        for error in errors:
            text = " ".join(str(error.get(key) or "") for key in ("title", "detail")).lower()
            pointer = str((error.get("source") or {}).get("pointer") or "").lower()
            if ("already been taken" in text or "already taken" in text) and (
                any(
                    name in text.split() or name in pointer.split("/")
                    for name in ("anime", "user", "anime_id", "user_id")
                )
                or "anime id" in text
                or "user id" in text
            ):
                return True
    except (ValueError, TypeError, AttributeError):
        pass
    return False


async def _edge(method: str, path: str, token: str | None = None, *, params=None, data=None) -> dict:
    url = path if path.startswith(("https://", "http://")) else f"{Config.KITSU_API_BASE}/{path}"
    headers = {"Accept": JSON_API}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if data is not None:
        headers["Content-Type"] = JSON_API
    try:
        response = await get_client().request(method, url, headers=headers, params=params, json=data)
    except httpx.TimeoutException:
        raise TimeoutError("Kitsu API timed out") from None
    except httpx.RequestError:
        raise KitsuAPIError() from None
    status = response.status_code
    if status == 401 and token:
        raise KitsuTokenInvalidError(status)
    if status == 422 and method == "POST" and _duplicate_entry(response):
        raise KitsuDuplicateEntryError(status)
    if not 200 <= status < 300:
        raise KitsuAPIError(status)
    try:
        payload = response.json()
    except ValueError:
        payload = None
    if not isinstance(payload, dict):
        raise KitsuAPIError()
    return payload


async def get_self(token: str) -> dict:
    payload = await _edge("GET", "users", token, params={"filter[self]": "true", "fields[users]": "name,slug,avatar"})
    users = payload.get("data") or []
    if len(users) != 1 or not users[0].get("id"):
        raise KitsuAPIError()
    user = users[0]
    attrs = user.get("attributes") or {}
    avatar = attrs.get("avatar") or {}
    return {
        "id": str(user["id"]),
        "username": attrs.get("slug") or attrs.get("name") or "",
        "avatar": next(
            (avatar[size] for size in ("medium", "small", "original", "tiny", "large") if avatar.get(size)), ""
        ),
    }


def _entries(payload: dict, fallback_anime_id: str | None = None) -> list[dict]:
    anime_by_id = {
        str(resource["id"]): resource.get("attributes") or {}
        for resource in payload.get("included") or []
        if resource.get("type") == "anime" and resource.get("id")
    }
    resources = payload.get("data")
    if isinstance(resources, dict):
        resources = [resources]
    if not isinstance(resources, list):
        raise KitsuAPIError()
    entries = []
    for resource in resources:
        relationship = (resource.get("relationships") or {}).get("anime") or {}
        anime_id = str((relationship.get("data") or {}).get("id") or fallback_anime_id or "")
        attrs = resource.get("attributes") or {}
        anime = anime_by_id.get(anime_id)
        entry = {key: attrs[key] for key in ENTRY_FIELDS if key in attrs}
        entry.update(
            id=str(resource["id"]),
            kitsu_id=anime_id,
            anime={key: anime[key] for key in ANIME_FIELDS if key in anime} if anime is not None else None,
        )
        entries.append(entry)
    return entries


async def get_library(token: str, user_id: str, status: str | None = None) -> LibraryResult:
    params = {**LIBRARY_FIELDS, "filter[userId]": user_id, "filter[kind]": "anime", "page[limit]": 500}
    if status:
        params["filter[status]"] = status
    url = f"{Config.KITSU_API_BASE}/library-entries"
    allowed_origin = origin(url)
    entries = {}
    try:
        async with asyncio.timeout(30):
            for _ in range(20):
                payload = await _edge("GET", url, token, params=params)
                for entry in _entries(payload):
                    entries[entry["id"]] = entry
                links = payload.get("links")
                if links is not None and not isinstance(links, dict):
                    break
                next_url = (links or {}).get("next")
                if next_url is None:
                    return LibraryResult(list(entries.values()), complete=True)
                if not next_url:
                    # A present but empty/malformed link isn't the end of the list.
                    break
                if isinstance(next_url, dict):
                    next_url = next_url.get("href")
                if not isinstance(next_url, str) or not next_url.strip():
                    break
                resolved = urldefrag(urljoin(url, next_url.strip())).url
                if resolved == urldefrag(url).url:
                    # A link back to the same URL (e.g. a bare "#fragment") isn't a next page.
                    break
                url = resolved
                if not allowed_origin or origin(url) != allowed_origin:
                    break
                params = None
    except TimeoutError:
        pass
    logger.warning("Kitsu library fetch incomplete after %d entries", len(entries))
    return LibraryResult(list(entries.values()), complete=False)


async def get_favorites(token: str, user_id: str, max_items: int = 500) -> LibraryResult:
    params = {
        "filter[itemType]": "Anime",
        "include": "item",
        "fields[anime]": ",".join(ANIME_FIELDS),
        "page[limit]": 20,
    }
    url = f"{Config.KITSU_API_BASE}/users/{user_id}/favorites"
    allowed_origin = origin(url)
    entries: dict[str, dict] = {}
    try:
        async with asyncio.timeout(30):
            for _ in range(max(1, (max_items + 19) // 20)):
                payload = await _edge("GET", url, token, params=params)
                anime_by_id = {
                    str(resource["id"]): resource.get("attributes") or {}
                    for resource in payload.get("included") or []
                    if resource.get("type") == "anime" and resource.get("id")
                }
                resources = payload.get("data") or []
                if not isinstance(resources, list):
                    raise KitsuAPIError()
                for resource in resources:
                    item_rel = (resource.get("relationships") or {}).get("item") or {}
                    anime_id = str((item_rel.get("data") or {}).get("id") or "")
                    if not anime_id or anime_id in entries:
                        continue
                    anime = anime_by_id.get(anime_id)
                    attrs = resource.get("attributes") or {}
                    entries[anime_id] = {
                        "id": str(resource.get("id") or anime_id),
                        "kitsu_id": anime_id,
                        "updatedAt": attrs.get("updatedAt") or attrs.get("createdAt"),
                        "anime": {key: anime[key] for key in ANIME_FIELDS if key in anime} if anime is not None else None,
                    }
                    if len(entries) >= max_items:
                        return LibraryResult(list(entries.values()), complete=True)
                links = payload.get("links")
                if links is not None and not isinstance(links, dict):
                    break
                next_url = (links or {}).get("next")
                if next_url is None:
                    return LibraryResult(list(entries.values()), complete=True)
                if not next_url:
                    # A present but empty/malformed link isn't the end of the list.
                    break
                if isinstance(next_url, dict):
                    next_url = next_url.get("href")
                if not isinstance(next_url, str) or not next_url.strip():
                    break
                resolved = urldefrag(urljoin(url, next_url.strip())).url
                if resolved == urldefrag(url).url:
                    # A link back to the same URL (e.g. a bare "#fragment") isn't a next page.
                    break
                url = resolved
                if not allowed_origin or origin(url) != allowed_origin:
                    break
                params = None
    except TimeoutError:
        pass
    logger.warning("Kitsu favorites fetch incomplete after %d entries", len(entries))
    return LibraryResult(list(entries.values()), complete=False)


async def get_library_entry(token: str, user_id: str, kitsu_id: str) -> dict | None:
    params = {**LIBRARY_FIELDS, "filter[userId]": user_id, "filter[animeId]": kitsu_id}
    results = _entries(await _edge("GET", "library-entries", token, params=params), kitsu_id)
    return next((entry for entry in results if entry["kitsu_id"] == kitsu_id), None)


async def get_episode_count(kitsu_id: str) -> int | None:
    try:
        result = await _edge("GET", f"anime/{kitsu_id}", params={"fields[anime]": "episodeCount,subtype"})
    except KitsuAPIError as error:
        if error.status == 404:
            return None
        raise
    return ((result.get("data") or {}).get("attributes") or {}).get("episodeCount")


async def create_entry(token: str, user_id: str, kitsu_id: str, attrs: dict) -> dict:
    data = {
        "type": ENTRY_TYPE,
        "attributes": attrs,
        "relationships": {
            "user": {"data": {"type": "users", "id": user_id}},
            "anime": {"data": {"type": "anime", "id": kitsu_id}},
        },
    }
    return _entries(await _edge("POST", "library-entries", token, data={"data": data}), kitsu_id)[0]


async def update_entry(token: str, entry_id: str, attrs: dict) -> dict:
    data = {"type": ENTRY_TYPE, "id": entry_id, "attributes": attrs}
    return _entries(await _edge("PATCH", f"library-entries/{entry_id}", token, data={"data": data}))[0]
