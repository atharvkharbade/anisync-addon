import logging

import httpx

from app.services.http import get_client
from config import Config

BASE_URL = Config.SIMKL_API_URL
TIMEOUT = 10

logger = logging.getLogger("anisync")


class SimklTokenInvalidError(Exception):
    pass


def _raise_for_status(resp):
    try:
        resp.raise_for_status()
    except httpx.HTTPStatusError as e:
        if resp.status_code in [401, 403]:
            raise SimklTokenInvalidError("Simkl token is invalid or expired") from e
        raise e


def _redirect_uri() -> str:
    return f"{Config.PROTOCOL}://{Config.REDIRECT_URL}/simkl-callback"


async def get_access_token(code: str) -> str:
    """Exchange authorization code for a Simkl access token."""
    client = get_client()
    payload = {
        "code": code,
        "client_id": Config.SIMKL_CLIENT_ID,
        "client_secret": Config.SIMKL_CLIENT_SECRET,
        "redirect_uri": _redirect_uri(),
        "grant_type": "authorization_code",
    }
    resp = await client.post(
        f"{BASE_URL}/oauth/token",
        json=payload,
        headers={
            "Content-Type": "application/json",
            "User-Agent": "AniSync/1.0",
        },
        timeout=TIMEOUT,
    )
    if resp.status_code != 200:
        try:
            data = resp.json()
        except ValueError:
            data = None
        error = data.get("error") if isinstance(data, dict) else None
        allowed_errors = (
            "invalid_grant", "invalid_client", "invalid_request", "unauthorized_client",
            "unsupported_grant_type", "invalid_scope", "access_denied",
        )
        logger.error("SIMKL_TOKEN_ERROR status=%d error=%s", resp.status_code, error if error in allowed_errors else "other")
    _raise_for_status(resp)
    data = resp.json()
    return data.get("access_token") or ""


async def get_user_details(token: str) -> dict:
    """Get the user's settings / details from Simkl."""
    client = get_client()
    headers = {
        "Authorization": f"Bearer {token}",
        "simkl-api-key": Config.SIMKL_CLIENT_ID,
        "User-Agent": "AniSync/1.0",
    }
    resp = await client.get(
        f"{BASE_URL}/users/settings",
        headers=headers,
        timeout=TIMEOUT,
    )
    _raise_for_status(resp)
    return resp.json()


async def get_user_anime_list(token: str, status: str | None = None) -> list:
    """Get the user's anime watchlist items (all or by status)."""
    client = get_client()
    headers = {
        "Authorization": f"Bearer {token}",
        "simkl-api-key": Config.SIMKL_CLIENT_ID,
        "User-Agent": "AniSync/1.0",
    }
    if status:
        status_map = {
            "watching": "watching",
            "plantowatch": "plantowatch",
            "completed": "completed",
            "hold": "hold",
            "dropped": "dropped",
        }
        simkl_status = status_map.get(status, "watching")
        url = f"{BASE_URL}/sync/all-items/anime/{simkl_status}?extended=full"
    else:
        url = f"{BASE_URL}/sync/all-items/anime?extended=full"

    # Fetch watchlist items
    resp = await client.get(
        url,
        headers=headers,
        timeout=TIMEOUT,
    )
    _raise_for_status(resp)
    data = resp.json()

    # Defensive parsing for direct list vs dictionary wrapped format
    if isinstance(data, dict):
        return data.get("anime", [])
    elif isinstance(data, list):
        return data
    return []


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
) -> bool:
    """Post watch history update to Simkl."""
    client = get_client()
    headers = {
        "Authorization": f"Bearer {token}",
        "simkl-api-key": Config.SIMKL_CLIENT_ID,
        "Content-Type": "application/json",
        "User-Agent": "AniSync/1.0",
    }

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
        ep_num = int(episode)
        season_num = int(season or 1)
        payload = {
            "shows": [
                {
                    "ids": ids,
                    "seasons": [{"number": season_num, "episodes": [{"number": ep_num}]}],
                }
            ]
        }

    try:
        resp = await client.post(
            f"{BASE_URL}/sync/history",
            json=payload,
            headers=headers,
            timeout=TIMEOUT,
        )
        _raise_for_status(resp)
        return True
    except SimklTokenInvalidError:
        raise
    except Exception as e:
        if raise_on_failure:
            raise
        logger.error("Failed to sync watch history to Simkl: %s", e)
        return False


async def add_to_list(
    token: str,
    ids: dict,
    status: str = "completed",
    content_type: str = "show",
) -> bool:
    """Add or update an item's status in the user's Simkl list."""
    client = get_client()
    headers = {
        "Authorization": f"Bearer {token}",
        "simkl-api-key": Config.SIMKL_CLIENT_ID,
        "Content-Type": "application/json",
        "User-Agent": "AniSync/1.0",
    }
    key = "movies" if content_type == "movie" else "shows"
    payload = {key: [{"ids": ids, "to": status}]}
    try:
        resp = await client.post(
            f"{BASE_URL}/sync/add-to-list",
            json=payload,
            headers=headers,
            timeout=TIMEOUT,
        )
        _raise_for_status(resp)
        return True
    except SimklTokenInvalidError:
        raise
    except Exception as e:
        logger.error("Failed to update Simkl list status to %s: %s", status, e)
        return False

