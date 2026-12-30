import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from typing import Literal

import httpx

from app.lib.log import get_logger
from app.lib.simkl_credentials import simkl_credentials, simkl_version_for_token
from app.services.http import get_client
from config import Config

BASE_URL = Config.SIMKL_API_URL
TIMEOUT = 10

logger = get_logger("sync")
auth_logger = get_logger("auth")
_rate_limit_observer: ContextVar[Callable[[dict], None] | None] = ContextVar("simkl_rate_limit_observer", default=None)


@contextmanager
def observe_rate_limits(callback: Callable[[dict], None]) -> Iterator[None]:
    """Observe rate-limit headers from authenticated Simkl responses in this async context."""
    tok = _rate_limit_observer.set(callback)
    try:
        yield
    finally:
        _rate_limit_observer.reset(tok)


def parse_retry_after(value: str | None, *, now: datetime | None = None) -> int | None:
    """Parse Retry-After as integer seconds or an HTTP date; return seconds or None."""
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    if text.isdigit():
        return int(text)
    try:
        target = parsedate_to_datetime(text)
        if target.tzinfo is None:
            target = target.replace(tzinfo=UTC)
        ref = now or datetime.now(UTC)
        return max(0, int((target - ref).total_seconds()))
    except (TypeError, ValueError, OverflowError):
        return None


def _parse_int_header(resp: httpx.Response, name: str) -> int | None:
    raw = resp.headers.get(name)
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    try:
        return int(text)
    except ValueError:
        return None


def _parse_reset_at(resp: httpx.Response) -> float | None:
    raw = resp.headers.get("x-ratelimit-reset")
    if not raw:
        return None
    text = str(raw).strip()
    if text.isdigit():
        val = int(text)
        if val > 1_000_000_000:
            return float(val)
        return time.time() + max(0, val)
    seconds = parse_retry_after(text)
    return (time.time() + seconds) if seconds is not None else None


class SimklTokenInvalidError(Exception):
    pass


class SimklRateLimitError(httpx.HTTPStatusError):
    def __init__(
        self,
        resp: httpx.Response,
        *,
        retry_after: int | None = None,
        remaining: int | None = None,
        error_code: str | None = None,
        reset_at: float | None = None,
    ):
        self.retry_after = retry_after
        self.remaining = remaining
        self.error_code = error_code
        self.reset_at = reset_at
        detail = f", {error_code}" if error_code else ""
        super().__init__(f"Simkl rate limited (HTTP 429{detail})", request=resp.request, response=resp)


async def _request(
    method: Literal["GET", "POST"],
    path: str,
    *,
    token=None,
    creds=None,
    params=None,
    json=None,
    data=None,
    auth=None,
    timeout=TIMEOUT,
):
    if token:
        version = simkl_version_for_token(token)
        if creds and creds.version != version:
            raise ValueError("Simkl token and client versions do not match")
        creds = creds or simkl_credentials(version)
    else:
        creds = creds or simkl_credentials("v1")
    client_id = creds.client_id
    query = {**(params or {}), "client_id": client_id, "app-name": "anisync", "app-version": Config.APP_VERSION}
    headers = {"User-Agent": f"AniSync/{Config.APP_VERSION}"}
    if token:
        headers.update({"Authorization": f"Bearer {token}", "simkl-api-key": client_id})
    url = f"{BASE_URL}{path}" if path.startswith("/") else path
    client = get_client()
    if method == "GET":
        resp = await client.get(url, params=query, headers=headers, timeout=timeout)
    else:
        resp = await client.post(url, params=query, headers=headers, json=json, data=data, auth=auth, timeout=timeout)
    if token:
        observer = _rate_limit_observer.get()
        if observer is not None:
            remaining = _parse_int_header(resp, "x-ratelimit-remaining")
            reset_at = _parse_reset_at(resp)
            if remaining is not None or resp.status_code == 429:
                try:
                    observer({
                        "status_code": resp.status_code,
                        "remaining": remaining,
                        "reset_at": reset_at,
                        "retry_after": parse_retry_after(resp.headers.get("Retry-After")) if resp.status_code == 429 else None,
                        "error_code": _error_code(resp) if resp.status_code == 429 else None,
                    })
                except Exception:
                    pass
    return resp


async def get_anime(simkl_id: str) -> dict | None:
    """Get public anime data, preserving the resolver's 200-only lookup."""
    response = await _request("GET", f"/anime/{simkl_id}", timeout=8)
    return response.json() if response.status_code == 200 else None


async def find_id_by_kitsu(kitsu_id: str) -> str | None:
    """The Simkl ID that Simkl itself matches to a Kitsu ID, if it knows exactly one."""
    response = await _request("GET", "/search/id", params={"kitsu": str(kitsu_id)}, timeout=8)
    response.raise_for_status()
    found = {str(item["ids"]["simkl"]) for item in response.json() or [] if (item.get("ids") or {}).get("simkl")}
    return found.pop() if len(found) == 1 and all(map(str.isdigit, found)) else None


class SimklScopeError(Exception):
    def __init__(self, reason: str):
        self.reason = reason
        super().__init__("Simkl authorization is missing the required permissions")


class SimklOAuthError(Exception):
    def __init__(self, code: str):
        self.code = code
        super().__init__(f"Simkl OAuth error: {code}")


def _error_code(resp: httpx.Response) -> str | None:
    try:
        body = resp.json()
    except ValueError:
        return None
    code = body.get("error") if isinstance(body, dict) else None
    return code if isinstance(code, str) else None


def _raise_for_status(resp: httpx.Response, token: str | None = None) -> None:
    if resp.status_code == 429:
        raise SimklRateLimitError(
            resp,
            retry_after=parse_retry_after(resp.headers.get("Retry-After")),
            remaining=_parse_int_header(resp, "x-ratelimit-remaining"),
            error_code=_error_code(resp),
            reset_at=_parse_reset_at(resp),
        )
    if resp.status_code in (401, 403):
        error = _error_code(resp)
        if resp.status_code == 401 and error == "user_token_required":
            auth_logger.error("Simkl resource request is missing a bearer token")
        elif resp.status_code == 403 and error in ("oauth2_token_required", "insufficient_scope"):
            raise SimklScopeError("legacy_login" if error == "oauth2_token_required" else "insufficient_scope")
        elif (
            not token
            or simkl_version_for_token(token) == "v1"
            or (resp.status_code == 401 and error == "invalid_token")
        ):
            raise SimklTokenInvalidError("Simkl token is invalid or expired")
    resp.raise_for_status()


async def _v2_token_request(data: dict) -> dict:
    creds = simkl_credentials("v2")
    if not creds.client_id or not creds.client_secret:
        auth_logger.error("Simkl V2 client credentials are missing")
        raise SimklOAuthError("invalid_client")
    resp = await _request("POST", creds.token_url, creds=creds, data=data, auth=(creds.client_id, creds.client_secret))
    if resp.is_error:
        error = _error_code(resp)
        if resp.status_code == 401 and error == "invalid_client":
            auth_logger.error("Simkl V2 client authentication failed")
            raise SimklOAuthError("invalid_client")
        if resp.status_code == 400 and error == "invalid_grant":
            raise SimklOAuthError("invalid_grant")
    resp.raise_for_status()
    return resp.json()


async def exchange_v2_code(code: str, code_verifier: str, redirect_uri: str) -> dict:
    return await _v2_token_request(
        {
            "grant_type": "authorization_code",
            "code": code,
            "code_verifier": code_verifier,
            "redirect_uri": redirect_uri,
        }
    )


async def revoke_refresh_token(refresh_token: str) -> None:
    creds = simkl_credentials("v2")
    if not creds.client_id or not creds.client_secret:
        raise SimklOAuthError("invalid_client")
    response = await _request(
        "POST",
        f"{creds.token_url.removesuffix('/token')}/revoke",
        creds=creds,
        data={"token": refresh_token},
        auth=(creds.client_id, creds.client_secret),
        timeout=5,
    )
    response.raise_for_status()


async def refresh_access_token(refresh_token: str) -> dict:
    return await _v2_token_request({"grant_type": "refresh_token", "refresh_token": refresh_token})


def v2_token_fields(data: dict, *, refresh_token: str | None = None) -> dict:
    """Build the fields common to a new grant and a refreshed grant."""
    access = data["access_token"]
    refresh = data.get("refresh_token") or refresh_token
    expires_in = int(data["expires_in"])
    if not access.startswith("simkl_at_") or not refresh or not refresh.startswith("simkl_rt_") or expires_in <= 0:
        raise ValueError("Invalid Simkl V2 token response")

    now = datetime.now(UTC).replace(tzinfo=None)
    fields = {
        "simkl_token_version": "v2",
        "simkl_access_token": access,
        "simkl_refresh_token": refresh,
        "simkl_expires_at": now + timedelta(seconds=expires_in),
        "simkl_refresh_expires_at": now + timedelta(days=180),
    }
    if "scope" in data:
        fields["simkl_scope"] = data["scope"]
    return fields


def redirect_uri() -> str:
    return f"{Config.PROTOCOL}://{Config.REDIRECT_URL}/simkl-callback"


async def get_access_token(code: str) -> str:
    """Exchange authorization code for a Simkl access token."""
    creds = simkl_credentials("v1")
    payload = {
        "code": code,
        "client_id": creds.client_id,
        "client_secret": creds.client_secret,
        "redirect_uri": redirect_uri(),
        "grant_type": "authorization_code",
    }
    resp = await _request("POST", creds.token_url, creds=creds, json=payload)
    if resp.status_code != 200:
        error = _error_code(resp)
        allowed_errors = (
            "invalid_grant",
            "invalid_client",
            "invalid_request",
            "unauthorized_client",
            "unsupported_grant_type",
            "invalid_scope",
            "access_denied",
        )
        auth_logger.error(
            "SIMKL_TOKEN_ERROR status=%d error=%s", resp.status_code, error if error in allowed_errors else "other"
        )
    _raise_for_status(resp)
    data = resp.json()
    return data.get("access_token") or ""


async def get_user_details(token: str) -> dict:
    """Get the user's settings / details from Simkl."""
    resp = await _request("GET", "/users/settings", token=token)
    _raise_for_status(resp, token)
    return resp.json()


def normalize_simkl_status(status: str) -> str:
    return "dropped" if status == "notinteresting" else status


def normalize_anime_list(items: list) -> list:
    for item in items:
        if isinstance(item, dict):
            for key in ("status", "list"):
                if item.get(key) == "notinteresting":
                    item[key] = "dropped"
    return items


async def get_activities(token: str) -> dict:
    response = await _request("GET", "/sync/activities", token=token)
    _raise_for_status(response, token)
    return response.json()


async def get_user_anime_list(token: str, status: str | None = None) -> list:
    """Get the user's anime watchlist items (all or by status)."""
    path = "/sync/all-items/anime"
    status = normalize_simkl_status(status) if status else None
    if status:
        known_statuses = ("watching", "plantowatch", "completed", "hold", "dropped")
        path += f"/{status if status in known_statuses else 'watching'}"

    params = {"extended": "full"}
    response = await _request("GET", path, token=token, params=params)
    canonical_missing = response.status_code == 404
    if status != "dropped" or not canonical_missing:
        items = _parse_anime_list(response, token)
        if items or status != "dropped":
            return items

    # The saved docs describe registration-dependent response names. Try both
    # filtered paths when the canonical spelling yields no list.
    response = await _request("GET", "/sync/all-items/anime/notinteresting", token=token, params=params)
    if response.status_code == 404 and not canonical_missing:
        return []
    return _parse_anime_list(response, token)


async def get_anime_changes(token: str, date_from: str) -> list:
    """Anime list entries added or changed after ``date_from`` (sent exactly as /sync/activities gave it)."""
    response = await _request(
        "GET", "/sync/all-items/anime", token=token, params={"extended": "full", "date_from": date_from},
    )
    return _parse_anime_list(response, token)


async def get_anime_simkl_ids(token: str) -> set[int]:
    """Every Simkl id on the user's anime lists: the small call Simkl asks for to spot removals."""
    response = await _request("GET", "/sync/all-items/anime", token=token, params={"extended": "simkl_ids_only"})
    ids = set()
    for item in _parse_anime_list(response, token):
        media = item.get("show") if isinstance(item.get("show"), dict) else item.get("anime")
        simkl_id = ((media if isinstance(media, dict) else item).get("ids") or {}).get("simkl")
        if str(simkl_id).isdigit():
            ids.add(int(simkl_id))
    return ids


async def get_anime_rating_changes(token: str, date_from: str) -> list:
    """Anime entries whose rating changed after ``date_from``; a rating change skips the list delta."""
    response = await _request("GET", "/sync/ratings/anime", token=token, params={"date_from": date_from})
    return _parse_anime_list(response, token)


def _parse_anime_list(response: httpx.Response, token: str) -> list:
    _raise_for_status(response, token)
    data = response.json()
    if isinstance(data, dict):
        data = data.get("anime")
    return normalize_anime_list(data) if isinstance(data, list) else []


class SimklScrobbleLimitedError(Exception):
    def __init__(
        self,
        *,
        collision: bool,
        retry_after: int | None = None,
        remaining: int | None = None,
        error_code: str | None = None,
        reset_at: float | None = None,
    ):
        self.collision = collision
        self.retry_after = retry_after
        self.remaining = remaining
        self.error_code = error_code
        self.reset_at = reset_at
        super().__init__("Simkl scrobble is rate limited")


async def scrobble(token: str, action: str, payload: dict, *, min_progress: int) -> str:
    if action not in ("start", "pause", "stop"):
        raise ValueError("Invalid Simkl scrobble action")
    params = {"min_progress": min_progress} if action in ("start", "stop") else None
    resp = await _request("POST", f"/scrobble/{action}", token=token, params=params, json=payload)
    if action == "stop" and resp.status_code == 409:
        return "scrobble"
    collision = resp.status_code == 400 and _error_code(resp) == "RATE_LIMIT"
    if collision or resp.status_code == 429:
        raise SimklScrobbleLimitedError(
            collision=collision,
            retry_after=parse_retry_after(resp.headers.get("Retry-After")) if resp.status_code == 429 else None,
            remaining=_parse_int_header(resp, "x-ratelimit-remaining") if resp.status_code == 429 else None,
            error_code=_error_code(resp) if resp.status_code == 429 else None,
            reset_at=_parse_reset_at(resp) if resp.status_code == 429 else None,
        )
    _raise_for_status(resp, token)
    body = resp.json()
    result = body.get("action") if isinstance(body, dict) else None
    if result not in {"start": ("start",), "pause": ("pause",), "stop": ("pause", "scrobble")}[action]:
        raise ValueError("Unexpected Simkl scrobble outcome")
    return result


async def sync_history(
    token: str,
    kitsu_id: str | None,
    mal_id: str | None,
    anilist_id: str | None,
    episode: int,
    content_type: str,
    simkl_id: str | None = None,
    season: int = 1,
    *,
    raise_on_failure: bool = False,
    episodes: list[tuple[int, int]] | None = None,
) -> bool:
    """Post watch history update to Simkl."""

    # Construct cross-platform IDs dictionary
    ids = {}
    if kitsu_id:
        ids["kitsu"] = str(kitsu_id)
    if mal_id:
        ids["mal"] = int(mal_id) if isinstance(mal_id, (int, str)) and str(mal_id).isdigit() else mal_id
    if anilist_id:
        ids["anilist"] = (
            int(anilist_id) if isinstance(anilist_id, (int, str)) and str(anilist_id).isdigit() else anilist_id
        )
    if simkl_id:
        ids["simkl"] = int(simkl_id) if isinstance(simkl_id, (int, str)) and str(simkl_id).isdigit() else simkl_id

    # Format the payload based on movie vs show content type
    if content_type == "movie":
        payload = {"movies": [{"ids": ids}]}
    else:
        by_season = {}
        for season_number, number in episodes or [(season or 1, episode)]:
            by_season.setdefault(int(season_number), []).append({"number": int(number)})
        payload = {
            "shows": [
                {"ids": ids, "seasons": [{"number": number, "episodes": items} for number, items in by_season.items()]}
            ]
        }

    try:
        resp = await _request("POST", "/sync/history", token=token, json=payload)
        _raise_for_status(resp, token)
        try:
            body = resp.json()
        except ValueError:
            body = None
        if not isinstance(body, dict):
            # An explicit episode batch needs the per-item result; a single write accepts any 2xx.
            return episodes is None
        # Simkl answers 2xx even when it could not match the item; nothing was written then.
        missing = body.get("not_found") or {}
        if isinstance(missing, dict) and any(missing.values()):
            return False
        return True
    except (SimklTokenInvalidError, SimklScopeError, SimklRateLimitError):
        raise
    except Exception as e:
        if raise_on_failure:
            raise
        logger.error("Failed to sync watch history to Simkl: %s", type(e).__name__)
        return False


async def add_to_list(
    token: str,
    ids: dict,
    status: str = "completed",
    content_type: str = "show",
) -> bool:
    """Add or update an item's status in the user's Simkl list."""
    key = "movies" if content_type == "movie" else "shows"
    payload = {key: [{"ids": ids, "to": status}]}
    try:
        resp = await _request("POST", "/sync/add-to-list", token=token, json=payload)
        _raise_for_status(resp, token)
        return True
    except (SimklTokenInvalidError, SimklScopeError, SimklRateLimitError):
        raise
    except Exception as e:
        logger.error("Failed to update Simkl list status to %s: %s", status, type(e).__name__)
        return False
