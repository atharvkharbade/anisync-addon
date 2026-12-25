import asyncio
import secrets
from urllib.parse import urlencode

import httpx

from app.services.http import get_client
from config import Config

AUTH_URL = "https://myanimelist.net/v1"
BASE_URL = Config.MAL_API_URL
N_BYTES = 64
TIMEOUT = 10
CODE_CHALLENGE_METHOD = "plain"


class MalTokenInvalidError(Exception):
    pass


def _is_client_error(resp) -> bool:
    """MAL refused AniSync itself (a wrong client ID or secret), which says nothing about the user's login."""
    try:
        return resp.json().get("error") == "invalid_client"
    except (ValueError, AttributeError):
        return False


def _raise_for_status(resp, *, sign_in: bool = False):
    """Only 401 is about the login. MAL answers 400 for bad parameters and 403 when it blocks traffic;
    on the sign-in endpoint 400 also means the code or refresh token was refused."""
    try:
        resp.raise_for_status()
    except httpx.HTTPStatusError as e:
        if sign_in and _is_client_error(resp):
            raise
        if resp.status_code == 401 or sign_in and resp.status_code == 400:
            raise MalTokenInvalidError("MAL token is invalid, expired, or revoked") from e
        raise e


# Errors raised before the request reached MAL, so a retry cannot repeat a call MAL already handled.
_UNSENT_ERRORS = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)


async def _request(method: str, url: str, *, single_use: bool = False, **kwargs) -> dict:
    """single_use: the call spends a credential (auth code or rotating refresh token), so only
    retry when MAL never saw it (connection errors, 429)."""
    client = get_client()
    for attempt in range(3):
        try:
            response = await client.request(method, url, timeout=TIMEOUT, **kwargs)
        except httpx.RequestError as error:
            if attempt == 2 or single_use and not isinstance(error, _UNSENT_ERRORS):
                raise
        else:
            retryable = response.status_code == 429 or not single_use and 500 <= response.status_code < 600
            if not retryable or attempt == 2:
                _raise_for_status(response, sign_in=single_use)
                return response.json()
        await asyncio.sleep(0.5 * (attempt + 1))


def _redirect_uri() -> str:
    return f"{Config.PROTOCOL}://{Config.REDIRECT_URL}/callback"


def _client_id() -> str:
    return Config.MAL_CLIENT_ID


def _client_secret() -> str:
    return Config.MAL_CLIENT_SECRET


# ── PKCE helpers ──────────────────────────────────────────────────────────────


def generate_pkce() -> tuple[str, str]:
    # Generate high-entropy verifier (43-128 characters)
    verifier = secrets.token_urlsafe(N_BYTES)[:128]
    # For plain method, challenge is same as verifier
    return verifier, verifier


def get_auth_url(code_challenge: str, state: str) -> str:
    params = urlencode(
        {
            "response_type": "code",
            "client_id": _client_id(),
            "state": state,
            "code_challenge": code_challenge,
            "code_challenge_method": CODE_CHALLENGE_METHOD,
            "redirect_uri": _redirect_uri(),
        }
    )
    return f"{AUTH_URL}/oauth2/authorize?{params}"


# ── Token management ──────────────────────────────────────────────────────────


async def get_access_token(code: str, code_verifier: str) -> dict:
    return await _request(
        "POST",
        f"{AUTH_URL}/oauth2/token",
        single_use=True,
        data={
            "client_id": _client_id(),
            "client_secret": _client_secret(),
            "grant_type": "authorization_code",
            "code": code,
            "code_verifier": code_verifier,
            "redirect_uri": _redirect_uri(),
        },
    )


async def refresh_token(refresh_tok: str) -> dict:
    return await _request(
        "POST",
        f"{AUTH_URL}/oauth2/token",
        single_use=True,
        data={
            "client_id": _client_id(),
            "client_secret": _client_secret(),
            "grant_type": "refresh_token",
            "refresh_token": refresh_tok,
        },
    )


async def get_user_details(token: str) -> dict:
    return await _request(
        "GET",
        f"{BASE_URL}/users/@me",
        headers={"Authorization": f"Bearer {token}"},
        params={"fields": "id,name,picture"},
        follow_redirects=True,
    )


# ── Anime data ────────────────────────────────────────────────────────────────


async def get_anime_details(token: str, anime_id: str) -> dict:
    fields = "id,title,alternative_titles,num_episodes,my_list_status{status,num_episodes_watched,start_date,finish_date,is_rewatching,num_times_rewatched}"
    return await _request(
        "GET",
        f"{BASE_URL}/anime/{anime_id}",
        headers={"Authorization": f"Bearer {token}"},
        params={"fields": fields, "nsfw": "true"},
        follow_redirects=True,
    )


COMPARE_LIST_FIELDS = (
    "id,title,alternative_titles,main_picture,num_episodes,status,mean,list_status,"
    "my_list_status{status,score,num_episodes_watched,updated_at,finish_date,is_rewatching,num_times_rewatched},"
    "genres,nsfw,media_type,start_date,start_season,end_date"
)


async def get_user_anime_list(
    token: str, status: str = "", limit: int = 100, offset: int = 0, fields: str | None = None
) -> dict:
    query_fields = fields or (
        "id,title,alternative_titles,main_picture,num_episodes,status,mean,list_status,"
        "my_list_status{status,score,num_episodes_watched,updated_at,finish_date,num_times_rewatched},"
        "genres,nsfw,media_type,start_date,start_season,end_date"
    )
    params = {"fields": query_fields, "limit": limit, "offset": offset, "nsfw": "true"}
    if status:
        params["status"] = status
    return await _request(
        "GET",
        f"{BASE_URL}/users/@me/animelist",
        headers={"Authorization": f"Bearer {token}"},
        params=params,
        follow_redirects=True,
    )


async def update_watch_status(
    token: str,
    anime_id: str,
    episode: int,
    status: str,
    start_date: str = "",
    finish_date: str = "",
    is_rewatching: bool | None = None,
    num_times_rewatched: int | None = None,
) -> dict:
    body: dict = {"status": status, "num_watched_episodes": episode}
    if start_date:
        body["start_date"] = start_date
    if finish_date:
        body["finish_date"] = finish_date
    if is_rewatching is not None:
        body["is_rewatching"] = "true" if is_rewatching else "false"
    if num_times_rewatched is not None:
        body["num_times_rewatched"] = num_times_rewatched

    return await _request(
        "PUT",
        f"{BASE_URL}/anime/{anime_id}/my_list_status",
        headers={"Authorization": f"Bearer {token}"},
        data=body,
        follow_redirects=True,
    )


# ── Public (Client-ID) helpers ────────────────────────────────────────────────

PUBLIC_ANIME_FIELDS = (
    "id,title,alternative_titles,main_picture,num_episodes,status,mean,"
    "genres,nsfw,media_type,start_date,start_season,synopsis"
)


async def _mal_public_get(path: str, params: dict, *, retries: int = 2) -> dict:
    client_id = _client_id()
    if not client_id:
        raise RuntimeError("MAL_CLIENT_ID not configured")
    client = get_client()
    headers = {"X-MAL-CLIENT-ID": client_id}
    url = f"{BASE_URL}{path}"
    for attempt in range(retries):
        try:
            resp = await client.get(url, headers=headers, params=params, timeout=TIMEOUT, follow_redirects=False)
            # MAL often answers /anime/{id} with a 307 to itself. Follow that, but never a redirect
            # to another host: it would carry AniSync's client ID with it.
            for _hop in range(2):
                if not resp.is_redirect:
                    break
                target = resp.next_request.url if resp.next_request else None
                if target is None or target.host != httpx.URL(BASE_URL).host or target.scheme != "https":
                    break
                resp = await client.get(target, headers=headers, timeout=TIMEOUT, follow_redirects=False)
            if resp.status_code == 429 and attempt < retries - 1:
                await asyncio.sleep(0.5 * (attempt + 1))
                continue
            resp.raise_for_status()
            return resp.json()
        except (TimeoutError, httpx.RequestError):
            if attempt == retries - 1:
                raise
            await asyncio.sleep(0.5 * (attempt + 1))
    raise httpx.RequestError("MAL public request failed")


async def get_anime_ranking(ranking_type: str, limit: int = 50) -> list[dict]:
    data = await _mal_public_get(
        "/anime/ranking",
        {"ranking_type": ranking_type, "limit": min(100, max(1, limit)), "fields": PUBLIC_ANIME_FIELDS},
    )
    return data.get("data") or []


async def get_seasonal_anime(year: int, season: str, limit: int = 50) -> list[dict]:
    data = await _mal_public_get(
        f"/anime/season/{int(year)}/{season.lower()}",
        {
            "sort": "anime_num_list_users",
            "limit": min(100, max(1, limit)),
            "fields": PUBLIC_ANIME_FIELDS,
        },
    )
    return data.get("data") or []


class MalPublicListError(Exception):
    def __init__(self, message: str, *, status: int | None = None):
        super().__init__(message)
        self.status = status


async def get_public_user_animelist(username: str, status: str | None = None, limit: int = 500) -> list[dict]:
    """Fetch a public MAL user's animelist using X-MAL-CLIENT-ID (never a user token)."""
    cap = min(500, max(1, limit))
    page_size = min(100, cap)
    params = {"fields": PUBLIC_ANIME_FIELDS, "limit": page_size, "nsfw": "true"}
    if status:
        params["status"] = status
    rows = []
    try:
        for offset in range(0, cap, page_size):
            data = await _mal_public_get(f"/users/{username}/animelist", {**params, "offset": offset})
            page = data.get("data") or []
            rows.extend(page)
            if not page or not (data.get("paging") or {}).get("next"):
                break
    except httpx.HTTPStatusError as exc:
        code = exc.response.status_code
        if code in (403, 404):
            raise MalPublicListError("MAL user not found or their list is private.", status=code) from None
        raise MalPublicListError(f"MAL returned HTTP {code}.", status=code) from None
    return rows[:cap]
