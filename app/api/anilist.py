import asyncio
from contextvars import ContextVar
from datetime import UTC, date, datetime, timedelta
from typing import Protocol

import httpx

from app.lib.log import get_logger
from app.services.http import get_client
from config import Config

logger = get_logger("http")


ANILIST_URL = Config.ANILIST_API_URL
DEFAULT_TIMEOUT = 4.0
AUTH_TIMEOUT = 15.0
SCROBBLE_TIMEOUT = 8.0
TIMEOUT = DEFAULT_TIMEOUT  # Backward compatibility for any external callers

VIEWER_QUERY = """
query {
  Viewer {
    id
    name
    avatar {
      large
    }
    mediaListOptions {
      scoreFormat
    }
  }
}
"""

MEDIA_QUERY = """
query ($mediaId: Int) {
  Media(id: $mediaId, type: ANIME) {
    id
    title {
      english
      romaji
      native
    }
    episodes
    status
    description
    averageScore
    coverImage {
      large
      extraLarge
    }
    bannerImage
    nextAiringEpisode {
      episode
      airingAt
      timeUntilAiring
    }
    mediaListEntry {
      progress
      status
      score
      repeat
      startedAt {
        year
        month
        day
      }
    }
  }
}
"""

# Show data only: no mediaListEntry, so it can go without the user's token.
PUBLIC_MEDIA_QUERY = """
query ($mediaId: Int) {
  Media(id: $mediaId, type: ANIME) {
    id
    title {
      english
      romaji
      native
    }
    episodes
    status
    description
    averageScore
    coverImage {
      large
      extraLarge
    }
    bannerImage
    nextAiringEpisode {
      episode
      airingAt
      timeUntilAiring
    }
  }
}
"""

SAVE_MUTATION = """
mutation ($mediaId: Int, $progress: Int, $status: MediaListStatus, $repeat: Int, $startedAt: FuzzyDateInput) {
  SaveMediaListEntry(mediaId: $mediaId, progress: $progress, status: $status, repeat: $repeat, startedAt: $startedAt) {
    id
    status
    progress
    repeat
  }
}
"""



class AnilistTokenInvalidError(Exception):
    """Exception raised when AniList API returns an invalid token error."""
    pass


class AnilistAPIError(Exception):
    """Exception raised when AniList API returns GraphQL errors or null data."""
    pass


class AnilistRecommendationDeferred(Exception):
    """A recommendation rebuild can retry later with its last good cache intact."""


class AttemptBudget(Protocol):
    async def before_attempt(self, *, shared_quota: bool = True) -> None: ...

    def rate_limited(self, retry_at: datetime) -> None: ...


recommendation_attempt_budget: ContextVar[AttemptBudget | None] = ContextVar(
    "recommendation_attempt_budget", default=None
)


async def _gql(
    token: str | None,
    query: str,
    variables: dict | None = None,
    timeout: float | None = None,
    *,
    retry_429: bool = True,
) -> dict:
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        "Referer": "https://anilist.co/",
        "Origin": "https://anilist.co",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"

    payload: dict = {"query": query}
    if variables:
        payload["variables"] = variables

    client = get_client()
    req_timeout = timeout if timeout is not None else DEFAULT_TIMEOUT

    retries = 4
    backoffs = [0.2, 0.5, 1.0, 1.5]
    budget = recommendation_attempt_budget.get()
    for attempt in range(retries):
        if budget is not None:
            await budget.before_attempt(shared_quota=not token)
        try:
            resp = await client.post(ANILIST_URL, json=payload, headers=headers, timeout=req_timeout)

            # Handle rate limiting (HTTP 429 Too Many Requests)
            if resp.status_code == 429:
                retry_after = resp.headers.get("Retry-After")
                raw_wait = int(retry_after) if (retry_after and retry_after.isdigit()) else 1.0
                if budget is not None and not token:
                    now = datetime.now(UTC)
                    reset = resp.headers.get("X-RateLimit-Reset", "")
                    retry_at = now + timedelta(seconds=raw_wait)
                    if reset.isdigit():
                        retry_at = max(retry_at, datetime.fromtimestamp(int(reset), UTC))
                    budget.rate_limited(retry_at)
                # In a rebuild, a long per-user lockout can't clear in time; give up and let it defer.
                if budget is not None and token and raw_wait > 5:
                    resp.raise_for_status()
                if not retry_429 or attempt == retries - 1:
                    resp.raise_for_status()
                wait_time = min(raw_wait, 5.0)
                logger.debug(
                    "AniList 429 rate limit hit. Retrying in %s seconds (attempt %s/%s)...",
                    wait_time,
                    attempt + 1,
                    retries,
                )
                await asyncio.sleep(wait_time)
                continue

            # AniList returns 401 for revoked/expired tokens, or 400/200 with error messages
            if resp.status_code == 401:
                raise AnilistTokenInvalidError("AniList token is invalid or expired.")

            if resp.status_code in (400, 200):
                try:
                    data = resp.json()
                    errors = data.get("errors", [])
                    for err in errors:
                        if err.get("message") == "Invalid token":
                            raise AnilistTokenInvalidError("AniList token is invalid or expired.")
                except AnilistTokenInvalidError:
                    raise
                except (ValueError, KeyError, TypeError):
                    pass

            resp.raise_for_status()
            return resp.json()

        except (TimeoutError, httpx.HTTPStatusError, httpx.RequestError) as e:
            # A 4xx gives the same answer on retry; 429 waits are handled above.
            if isinstance(e, httpx.HTTPStatusError) and 400 <= e.response.status_code < 500:
                raise e
            if attempt == retries - 1:
                raise e
            sleep_time = backoffs[attempt] if attempt < len(backoffs) else 1.0
            logger.debug("AniList query request error (attempt %s/%s): %s (retrying in %ss)", attempt + 1, retries, type(e).__name__, sleep_time)
            await asyncio.sleep(sleep_time)

    raise httpx.RequestError("AniList query failed after retries")


async def get_viewer(token: str, timeout: float = AUTH_TIMEOUT) -> dict:
    data = await _gql(token, VIEWER_QUERY, timeout=timeout)
    return (data.get("data") or {}).get("Viewer") or {}


async def get_media_status(token: str, anilist_id: int, use_cache: bool = True) -> dict:
    from app.services.db import cache_anilist_media, get_cached_anilist_media

    # Check local MongoDB cache first if use_cache is True
    if use_cache:
        cached = get_cached_anilist_media(anilist_id)
        if cached:
            return cached

    data = await _gql(token, MEDIA_QUERY, {"mediaId": anilist_id})
    media = (data.get("data") or {}).get("Media")
    if media:
        cache_anilist_media(anilist_id, media)
    return media


async def get_public_media(anilist_id: int) -> dict | None:
    """Public show data through the shared proxies, never with a user's token."""
    from app.services.db import cache_anilist_media, get_cached_anilist_media

    cached = get_cached_anilist_media(anilist_id)
    if cached:
        return cached
    data = await _gql(None, PUBLIC_MEDIA_QUERY, {"mediaId": anilist_id})
    media = (data.get("data") or {}).get("Media")
    if media:
        cache_anilist_media(anilist_id, media)
    return media


async def save_entry(
    token: str,
    anilist_id: int,
    progress: int,
    status: str,
    repeat: int | None = None,
    timeout: float = SCROBBLE_TIMEOUT,
    started_at: dict | None = None,
) -> dict:
    variables = {"mediaId": anilist_id, "progress": progress, "status": status}
    if repeat is not None:
        variables["repeat"] = repeat
    if started_at is not None:
        variables["startedAt"] = started_at
    data = await _gql(
        token,
        SAVE_MUTATION,
        variables,
        timeout=timeout,
    )
    if not data or not isinstance(data, dict) or not data.get("data"):
        errors = (data or {}).get("errors", [])
        raise AnilistAPIError(f"AniList mutation failed: {errors}")
    save_media = data["data"].get("SaveMediaListEntry")
    if not save_media:
        raise AnilistAPIError(f"AniList response missing SaveMediaListEntry: {data}")
    return save_media


USER_LIST_QUERY = """
query ($userId: Int, $status: MediaListStatus, $chunk: Int) {
  MediaListCollection(userId: $userId, type: ANIME, status: $status, chunk: $chunk) {
    hasNextChunk
    lists {
      name
      isCustomList
      status
      entries {
        id
        status
        score
        recommendationScore: score(format: POINT_10_DECIMAL)
        progress
        repeat
        updatedAt
        completedAt { year month day }
        media {
          id
          idMal
          episodes
          format
          description
          genres
          synonyms
          isAdult
          status
          averageScore
          startDate {
            year
            month
            day
          }
          endDate {
            year
            month
            day
          }
          seasonYear
          nextAiringEpisode {
            episode
            airingAt
          }
          title {
            userPreferred
            english
            romaji
            native
          }
          coverImage {
            extraLarge
            large
            medium
          }
          bannerImage
        }
      }
    }
  }
}
"""

# 500 entries per chunk; only a guard against a paging loop (50,000 entries).
_MAX_LIST_CHUNKS = 100


async def get_user_anime_list(token: str, user_id: int, status: str = None) -> dict:
    """The user's list, merged across AniList's 500-entry chunks.

    ``hasNextChunk`` stays true only when the chunk cap was reached, so callers can tell the list is partial.
    """
    variables = {"userId": user_id}
    if status:
        variables["status"] = status
    merged: dict = {}
    for chunk in range(1, _MAX_LIST_CHUNKS + 1):
        data = await _gql(token, USER_LIST_QUERY, {**variables, "chunk": chunk})
        collection = (data.get("data") or {}).get("MediaListCollection") or {}
        if chunk == 1:
            merged = collection
        else:
            merged.setdefault("lists", [])
            merged["lists"].extend(collection.get("lists") or [])
        merged["hasNextChunk"] = bool(collection.get("hasNextChunk"))
        if not merged["hasNextChunk"]:
            break
    return merged


LIST_ENTRY_IDS_QUERY = """
query ($userId: Int, $chunk: Int) {
  MediaListCollection(userId: $userId, type: ANIME, chunk: $chunk) {
    hasNextChunk
    lists {
      entries {
        id
        mediaId
        status
        updatedAt
      }
    }
  }
}
"""


async def get_outdated_duplicate_entries(token: str, user_id: int) -> list[dict]:
    """List entries to ignore because AniList holds a newer entry for the same show.

    An AniList bug left some lists with two entries for one show, e.g. Completed plus an old Watching one.
    The entry updated last counts; on a tie, a completed one.
    """
    shows: dict[int, dict[int, dict]] = {}
    for chunk in range(1, _MAX_LIST_CHUNKS + 1):
        data = await _gql(token, LIST_ENTRY_IDS_QUERY, {"userId": user_id, "chunk": chunk}, retry_429=False)
        collection = (data.get("data") or {}).get("MediaListCollection")
        if data.get("errors") or not collection or not isinstance(collection.get("lists"), list):
            raise AnilistAPIError("Could not load AniList entry IDs.")
        for row in collection["lists"]:
            for entry in row.get("entries") or []:
                # The same entry also appears in each custom list it is on, so key by entry ID.
                shows.setdefault(entry["mediaId"], {})[entry["id"]] = entry
        if not collection.get("hasNextChunk"):
            break
    else:
        raise AnilistAPIError("AniList list is too long to check for duplicates.")

    outdated = []
    for entries in shows.values():
        if len(entries) > 1:
            ranked = sorted(
                entries.values(), key=lambda e: (e.get("updatedAt") or 0, e.get("status") == "COMPLETED", e["id"]),
            )
            outdated.extend({"id": e["id"], "updatedAt": e.get("updatedAt") or 0} for e in ranked[:-1])
    return outdated


def anilist_custom_list_key(name: str) -> str:
    """Stable 10-hex-character key derived from an AniList custom list name."""
    import hashlib

    return hashlib.sha1(str(name).encode("utf-8")).hexdigest()[:10]


USER_FAVOURITES_QUERY = """
query ($userId: Int, $page: Int) {
  User(id: $userId) {
    favourites {
      anime(page: $page, perPage: 50) {
        pageInfo {
          hasNextPage
        }
        nodes {
          id
          idMal
          episodes
          format
          description
          genres
          synonyms
          isAdult
          status
          averageScore
          startDate { year month day }
          endDate { year month day }
          seasonYear
          nextAiringEpisode { episode airingAt }
          title {
            userPreferred
            english
            romaji
            native
          }
          coverImage {
            extraLarge
            large
            medium
          }
          bannerImage
        }
      }
    }
  }
}
"""


async def get_user_favourites(token: str, user_id: int, max_items: int = 500) -> list[dict]:
    """Fetch all pages of a user's AniList favourite anime, capped at max_items."""
    nodes: list[dict] = []
    seen: set[int] = set()
    page = 1
    max_pages = max(1, (max_items + 49) // 50)
    while page <= max_pages and len(nodes) < max_items:
        data = await _gql(token, USER_FAVOURITES_QUERY, {"userId": user_id, "page": page})
        if data.get("errors") or not (data.get("data") or {}).get("User"):
            raise AnilistAPIError("Could not load AniList favourites.")
        anime_conn = (((data.get("data") or {}).get("User") or {}).get("favourites") or {}).get("anime") or {}
        page_nodes = anime_conn.get("nodes") or []
        for node in page_nodes:
            if not isinstance(node, dict) or not node.get("id"):
                continue
            mid = int(node["id"])
            if mid in seen:
                continue
            seen.add(mid)
            nodes.append(node)
            if len(nodes) >= max_items:
                break
        page_info = anime_conn.get("pageInfo") or {}
        if not page_info.get("hasNextPage") or not page_nodes:
            break
        page += 1
    return nodes


async def get_user_custom_anime_lists(token: str, user_id: int) -> list[dict]:
    """Return MediaListCollection custom anime lists (isCustomList == True) for a user."""
    lists = {}
    for chunk in range(1, 21):
        data = await _gql(token, USER_LIST_QUERY, {"userId": user_id, "chunk": chunk})
        collection = (data.get("data") or {}).get("MediaListCollection")
        if data.get("errors") or not collection or not isinstance(collection.get("lists"), list):
            raise AnilistAPIError("Could not load AniList custom lists.")
        for row in collection["lists"]:
            if isinstance(row, dict) and row.get("isCustomList") and row.get("name"):
                target = lists.setdefault(row["name"], {**row, "entries": []})
                target["entries"].extend(row.get("entries") or [])
        if not collection.get("hasNextChunk"):
            return list(lists.values())
    raise AnilistAPIError("Could not load AniList custom lists.")


PUBLIC_USER_LIST_QUERY = """
query ($userName: String) {
  MediaListCollection(userName: $userName, type: ANIME) {
    lists {
      name
      isCustomList
      status
      entries {
        id
        status
        score
        progress
        updatedAt
        media {
          id
          idMal
          episodes
          format
          description
          genres
          tags { name rank }
          isAdult
          status
          averageScore
          startDate { year month day }
          seasonYear
          nextAiringEpisode { episode airingAt }
          title {
            userPreferred
            english
            romaji
            native
          }
          coverImage {
            extraLarge
            large
            medium
          }
          bannerImage
        }
      }
    }
  }
}
"""

FILTERED_SEARCH_QUERY = """
query (
  $page: Int,
  $perPage: Int,
  $genres: [String],
  $tags: [String],
  $formats: [MediaFormat],
  $status: MediaStatus,
  $season: MediaSeason,
  $seasonYear: Int,
  $startDateGreater: FuzzyDateInt,
  $startDateLesser: FuzzyDateInt,
  $averageScoreGreater: Int,
  $sort: [MediaSort]
) {
  Page(page: $page, perPage: $perPage) {
    pageInfo { hasNextPage }
    media(
      type: ANIME,
      genre_in: $genres,
      tag_in: $tags,
      format_in: $formats,
      status: $status,
      season: $season,
      seasonYear: $seasonYear,
      startDate_greater: $startDateGreater,
      startDate_lesser: $startDateLesser,
      averageScore_greater: $averageScoreGreater,
      sort: $sort
    ) {
      id
      idMal
      episodes
      format
      description
      genres
      tags { name rank }
      isAdult
      status
      averageScore
      startDate { year month day }
      seasonYear
      nextAiringEpisode { episode airingAt }
      title {
        userPreferred
        english
        romaji
        native
      }
      coverImage {
        extraLarge
        large
        medium
      }
      bannerImage
    }
  }
}
"""


async def get_public_user_list(username: str, list_spec: str) -> list[dict]:
    """Fetch a public AniList user's status list or custom:<name> list."""
    try:
        data = await _gql(None, PUBLIC_USER_LIST_QUERY, {"userName": username})
    except httpx.HTTPStatusError as error:
        # AniList answers 404 for an unknown user and for a private list.
        if error.response.status_code == 404:
            raise AnilistAPIError("AniList user not found or list is private.") from None
        raise
    if data.get("errors"):
        raise AnilistAPIError("AniList user not found or list is private.")
    collection = (data.get("data") or {}).get("MediaListCollection")
    if not collection or not isinstance(collection.get("lists"), list):
        raise AnilistAPIError("AniList user not found or list is private.")
    lists = collection.get("lists") or []
    entries = []
    if list_spec.startswith("custom:"):
        target_name = list_spec[len("custom:") :]
        matching = [lst for lst in lists if lst.get("isCustomList") and lst.get("name") == target_name]
        if not matching:
            raise AnilistAPIError("AniList custom list was not found.")
        for lst in matching:
            entries.extend(lst.get("entries") or [])
    else:
        target_status = list_spec.upper()
        for lst in lists:
            if not lst.get("isCustomList") and str(lst.get("status") or "").upper() == target_status:
                entries.extend(lst.get("entries") or [])
    return entries


async def search_anime_filtered(
    params: dict,
    max_items: int = 100,
    *,
    as_of_date: date | None = None,
) -> list[dict]:
    """Run a filtered AniList anime search across up to 2 pages (max_items)."""
    variables: dict = {
        "perPage": min(50, max_items),
        "sort": [params.get("sort") or "POPULARITY_DESC"],
    }
    if params.get("genres"):
        variables["genres"] = list(params["genres"])
    if params.get("tags"):
        variables["tags"] = list(params["tags"])
    if params.get("format"):
        variables["formats"] = list(params["format"])
    if params.get("status"):
        variables["status"] = params["status"]
    if params.get("season"):
        variables["season"] = params["season"]
    if params.get("seasonYear"):
        variables["seasonYear"] = int(params["seasonYear"])
    if params.get("yearFrom"):
        variables["startDateGreater"] = int(params["yearFrom"]) * 10000
    if params.get("yearTo"):
        variables["startDateLesser"] = int(params["yearTo"]) * 10000 + 1232
    if params.get("startedLastDays") or params.get("startingNextDays"):
        today = as_of_date or datetime.now(UTC).date()
        if params.get("startedLastDays"):
            days = int(params["startedLastDays"])
            start_edge = today - timedelta(days=days)
            end_edge = today + timedelta(days=1)
        else:
            days = int(params["startingNextDays"])
            start_edge = today
            end_edge = today + timedelta(days=days + 1)
        variables["startDateGreater"] = start_edge.year * 10000 + start_edge.month * 100 + start_edge.day
        variables["startDateLesser"] = end_edge.year * 10000 + end_edge.month * 100 + end_edge.day
    if params.get("minScore"):
        variables["averageScoreGreater"] = max(0, int(params["minScore"]) - 1)

    results: list[dict] = []
    seen: set[int] = set()
    max_pages = max(1, (max_items + 49) // 50)
    for page in range(1, max_pages + 1):
        variables["page"] = page
        data = await _gql(None, FILTERED_SEARCH_QUERY, variables)
        if data.get("errors") or not (data.get("data") or {}).get("Page"):
            raise AnilistAPIError("Could not load AniList search results.")
        page_obj = (data.get("data") or {}).get("Page") or {}
        media_list = page_obj.get("media") or []
        for media in media_list:
            if not isinstance(media, dict) or not media.get("id"):
                continue
            mid = int(media["id"])
            if mid in seen:
                continue
            seen.add(mid)
            results.append(media)
            if len(results) >= max_items:
                return results
        if not (page_obj.get("pageInfo") or {}).get("hasNextPage") or not media_list:
            break
    return results


