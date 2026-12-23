"""Nuvio profile, playback and addon operations."""
import asyncio
import json
from base64 import urlsafe_b64decode
from dataclasses import dataclass
from urllib.parse import urlsplit
from uuid import UUID

import httpx

from app.services.http import get_client
from config import Config

TIMEOUT = httpx.Timeout(7, connect=4, pool=2)
# The page size Nuvio's own app uses; the server caps a page at 1000 rows.
PAGE_SIZE = 900
PAGE_TIMEOUT = httpx.Timeout(20, connect=4, pool=2)
# Nuvio returns at most p_limit progress rows; 200 cut off active accounts (368 seen), which left
# recommendation history permanently incomplete and blocked new theme rows and slot rotation.
PROGRESS_LIMIT = 2000
DEFAULT_PROFILE_ID = "default"


class NuvioError(Exception):
    pass


class RequestTimeout(NuvioError):
    pass


class InvalidSession(NuvioError):
    pass


class RejectedRefresh(InvalidSession):
    pass


class NuvioConflict(NuvioError):
    pass


class ProfileUnavailable(NuvioError):
    pass


@dataclass(frozen=True)
class Profile:
    id: str
    index: int
    name: str
    uses_primary_addons: bool
    locked: bool


@dataclass(frozen=True)
class AccessSession:
    access_token: str
    refresh_token: str
    expires_in: int


def browser_config() -> dict | None:
    base = Config.NUVIO_BASE_URL
    key = Config.NUVIO_PUBLISHABLE_KEY
    try:
        url = urlsplit(base)
        _ = url.port
    except ValueError:
        return None
    if (
        url.username is not None or url.query or url.fragment or url.path
        or not url.hostname or url.scheme not in ("http", "https")
        or (url.scheme == "http" and url.hostname not in ("localhost", "127.0.0.1", "::1"))
        or not key.startswith("sb_publishable_")
    ):
        return None
    return {"base": base, "key": key}


def uuid(value) -> str:
    try:
        return str(UUID(value))
    except (TypeError, ValueError, AttributeError):
        raise NuvioError() from None


def _refresh_rejected(status: int, body) -> bool:
    # Unverified: which Supabase rejection codes the deployment returns.
    code = (body.get("error_code") or body.get("code") or body.get("error")) if isinstance(body, dict) else None
    return status in (400, 401) and isinstance(code, str) and code in {
        "invalid_grant", "refresh_token_not_found", "refresh_token_already_used", "session_not_found",
    }


async def _request(
    method: str, path: str, *, token: str | None = None, body=None, params=None, headers=None,
    expected_status: int | None = None, timeout: httpx.Timeout = TIMEOUT,
):
    config = browser_config()
    if not config:
        raise NuvioError()
    outgoing = {"apikey": config["key"], "Accept": "application/json", **(headers or {})}
    if token:
        outgoing["Authorization"] = f"Bearer {token}"
    try:
        response = await get_client().request(
            method, config["base"] + path, headers=outgoing, json=body,
            params=params, timeout=timeout, follow_redirects=False,
        )
        try:
            data = response.json()
        except ValueError:
            data = None
    except httpx.TimeoutException:
        raise RequestTimeout() from None
    except httpx.HTTPError:
        raise NuvioError() from None
    if path == "/auth/v1/token" and _refresh_rejected(response.status_code, data):
        raise RejectedRefresh()
    if response.status_code == 401:
        raise InvalidSession()
    if response.status_code == 409:
        raise NuvioConflict()
    if not response.is_success or (expected_status is not None and response.status_code != expected_status):
        raise NuvioError()
    return data


async def get_user(token: str) -> dict:
    result = await _request("GET", "/auth/v1/user", token=token)
    if not isinstance(result, dict):
        raise NuvioError()
    return {**result, "id": uuid(result.get("id"))}


def verified_session_id(verified_token: str) -> str:
    # Unverified: Nuvio access JWTs carry Supabase's session_id. Call only after /user accepted the token.
    try:
        payload = verified_token.split(".")[1]
        claims = json.loads(urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        return uuid(claims.get("session_id"))
    except (IndexError, ValueError, AttributeError, TypeError):
        raise InvalidSession() from None


async def refresh(token: str) -> AccessSession:
    async def attempt():
        async with asyncio.timeout(8):
            return await _request(
                "POST", "/auth/v1/token", body={"refresh_token": token}, params={"grant_type": "refresh_token"},
            )

    try:
        result = await attempt()
    except (RequestTimeout, TimeoutError):
        # Nuvio briefly accepts the previous token after rotation.
        result = await attempt()
    if not isinstance(result, dict):
        raise NuvioError()
    access, rotated = result.get("access_token"), result.get("refresh_token")
    if not isinstance(access, str) or not access or not isinstance(rotated, str) or not rotated:
        raise NuvioError()
    seconds = result.get("expires_in", 3600)
    if type(seconds) is not int or seconds <= 0:
        raise NuvioError()
    return AccessSession(access, rotated, seconds)


async def handoff(access: str, supplied_refresh: str, expected_user: str) -> tuple[AccessSession, str]:
    expected_session = verified_session_id(access)
    rotated = await refresh(supplied_refresh)
    identity = await get_user(rotated.access_token)
    if identity["id"] != expected_user or verified_session_id(rotated.access_token) != expected_session:
        raise InvalidSession()
    return rotated, expected_session


async def logout(token: str) -> None:
    # Unverified: scope=local revokes only the session handed to AniSync.
    await _request("POST", "/auth/v1/logout", token=token, params={"scope": "local"})


async def _rpc(name: str, token: str, body=None, *, timeout: httpx.Timeout = TIMEOUT) -> list[dict]:
    rows = await _request("POST", f"/rest/v1/rpc/{name}", token=token, body=body, timeout=timeout)
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise NuvioError()
    return rows


async def profiles(token: str, account_id: str) -> list[Profile]:
    # Unverified: profile UUIDs survive edits, and the public API has no PIN unlock for these profiles.
    rows = await _rpc("sync_pull_profiles", token)
    if not rows:
        return [Profile(DEFAULT_PROFILE_ID, 1, "Default", False, False)]
    result = []
    seen = set()
    for row in rows:
        index = row.get("profile_index")
        if uuid(row.get("user_id")) != account_id or type(index) is not int or not 1 <= index <= 6 or index in seen:
            raise NuvioError()
        seen.add(index)
        result.append(Profile(
            uuid(row.get("id")), index, str(row.get("name") or f"Profile {index}")[:120],
            row.get("uses_primary_addons") is True, row.get("pin_enabled") is True,
        ))
    return sorted(result, key=lambda profile: profile.index)


def select_profile(profiles: list[Profile], index: int, record_id: str | None = None) -> Profile:
    selected = next((profile for profile in profiles if profile.index == index), None)
    if not selected or selected.locked or (record_id and selected.id != record_id):
        raise ProfileUnavailable()
    return selected


async def addon_rows(token: str, account_id: str, profile_index: int) -> list[dict]:
    rows = await _request("GET", "/rest/v1/addons", token=token, params={
        "select": "id,url,sort_order,name,enabled", "user_id": f"eq.{account_id}", "profile_id": f"eq.{profile_index}",
    })
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise NuvioError()
    return rows


async def remove_addon(token: str, account_id: str, profile_index: int, row: dict) -> None:
    # Scope the delete to the previously verified row and profile. Require proof
    # of deletion because a policy-filtered request can succeed with no changes.
    deleted = await _request("DELETE", "/rest/v1/addons", token=token, params={
        "select": "id", "user_id": f"eq.{account_id}", "profile_id": f"eq.{profile_index}",
        "id": f"eq.{row['id']}", "sort_order": f"eq.{row['sort_order']}",
    }, headers={"Prefer": "return=representation"})
    if deleted != [{"id": row["id"]}]:
        raise NuvioError()


async def insert_addon(token: str, account_id: str, profile_index: int, manifest: str, sort_order: int,
                       *, name: str = "AniSync", enabled: bool = True) -> None:
    await _request("POST", "/rest/v1/addons", token=token, headers={"Prefer": "return=minimal"}, body={
        "user_id": account_id, "profile_id": profile_index, "url": manifest,
        "name": name, "enabled": enabled, "sort_order": sort_order,
    })


async def set_addon_order(token: str, row_id: str, sort_order: int) -> None:
    # Row-level security limits the update to the signed-in account's own rows.
    await _request("PATCH", "/rest/v1/addons", token=token, params={"id": f"eq.{row_id}"}, body={
        "sort_order": sort_order,
    })


async def watched_page(token: str, profile_index: int, page: int) -> list[dict]:
    """One page of watched rows, newest ``watched_at`` first."""
    return await _rpc("sync_pull_watched_items", token, {
        "p_profile_id": profile_index, "p_page": page, "p_page_size": PAGE_SIZE,
    }, timeout=PAGE_TIMEOUT)


DELTA_LIMIT = 1000


async def watched_delta(token: str, profile_index: int, since_event_id: int) -> list[dict]:
    """Watched-history upsert/delete events after ``since_event_id``, oldest first (at most DELTA_LIMIT)."""
    return await _rpc("sync_pull_watched_items_delta", token, {
        "p_profile_id": profile_index, "p_since_event_id": since_event_id, "p_limit": DELTA_LIMIT,
    })


async def watched_cursor(token: str, profile_index: int) -> int:
    cursor = await _request("POST", "/rest/v1/rpc/sync_get_watched_items_delta_cursor", token=token, body={
        "p_profile_id": profile_index,
    })
    if type(cursor) is not int or cursor < 0:
        raise NuvioError()
    return cursor


async def push_watched(token: str, profile_index: int, items: list[dict]) -> None:
    await _request("POST", "/rest/v1/rpc/sync_push_watched_items", token=token, body={
        "p_profile_id": profile_index, "p_items": items,
    }, expected_status=204)


async def watch_progress(token: str, profile_index: int) -> list[dict]:
    # Unverified live: fields written for AniSync playback and whether delta can establish rows beyond this cap.
    return await _rpc("sync_pull_watch_progress", token, {"p_profile_id": profile_index, "p_limit": PROGRESS_LIMIT})


async def push_watch_progress(token: str, profile_index: int, entries: list[dict]) -> None:
    await _request("POST", "/rest/v1/rpc/sync_push_watch_progress", token=token, body={
        "p_profile_id": profile_index, "p_entries": entries,
    }, expected_status=204)


async def delete_watch_progress(token: str, profile_index: int, keys: list[str]) -> None:
    await _request("POST", "/rest/v1/rpc/sync_delete_watch_progress", token=token, body={
        "p_profile_id": profile_index, "p_keys": keys,
    }, expected_status=204)
