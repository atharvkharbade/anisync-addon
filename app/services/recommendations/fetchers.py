
from collections.abc import Callable
from contextlib import nullcontext

import httpx

from app.api import anilist as anilist_api
from app.lib.log import get_logger
from app.services.http import get_client
from app.services.recommendations.shared_cache import (
    cached_seed_docs,
    cached_seed_rows,
    continuation_pages,
    save_seed_rows,
)
from config import Config

logger = get_logger("recs")


MAL_REC_FIELDS = (
    "recommendations{node{id,title,alternative_titles,main_picture,genres,start_season,media_type,popularity,mean,"
    "synopsis,average_episode_duration,status,num_episodes,nsfw}}"
)
# Uncached MAL calls per rebuild. Results are shared, so later rebuilds mostly hit the cache.
MAL_CALLS_PER_REBUILD = 8


class MalBudget:
    """Uncached MAL calls left in one rebuild; a 429 or server error stops MAL for the rest of it."""

    def __init__(self, calls: int = MAL_CALLS_PER_REBUILD):
        self.calls = calls
        self.stopped = False

    def take(self) -> bool:
        if self.stopped or self.calls <= 0:
            return False
        self.calls -= 1
        return True


async def get_mal_recommendations_for_id(
    token: str | None, mal_id: str, budget: MalBudget | None = None,
) -> list[dict]:
    """MAL community recommendations with full metadata: the user's token if linked, else AniSync's client ID.

    Cached for everyone under ``malv2:{id}``. Older ``mal:{id}`` rows held bare Jikan titles that the
    strict filters always dropped, so they are no longer read.
    """
    key = f"malv2:{mal_id}"
    cached = cached_seed_rows([key])
    if key in cached:
        return cached[key]
    if budget is not None and not budget.take():
        return []
    params = {"fields": MAL_REC_FIELDS}
    try:
        if token:
            response = await get_client().get(
                f"{Config.MAL_API_URL}/anime/{mal_id}", params=params,
                headers={"Authorization": f"Bearer {token}"}, timeout=10, follow_redirects=True,
            )
            if response.status_code != 200:
                if budget is not None and (response.status_code == 429 or response.status_code >= 500):
                    budget.stopped = True
                return []
            data = response.json()
        elif Config.MAL_CLIENT_ID:
            from app.api import mal as mal_api

            data = await mal_api._mal_public_get(f"/anime/{mal_id}", params)
        else:
            return []
    except httpx.HTTPStatusError as error:
        if budget is not None and (error.response.status_code == 429 or error.response.status_code >= 500):
            budget.stopped = True
        return []
    except (httpx.HTTPError, TimeoutError, ValueError) as error:
        logger.warning("MAL recommendations unavailable for MAL ID %s: %s", mal_id, type(error).__name__)
        if budget is not None:
            budget.stopped = True
        return []
    items = [row for row in data.get("recommendations") or [] if (row.get("node") or {}).get("id")]
    save_seed_rows({key: items})
    return items


SEED_PAGE_SIZE = 25
# AniList lists a few hundred recommendations at most for even the biggest shows.
MAX_SEED_PAGES = 40


async def get_anilist_recommendations_bulk(
    token: str | None, anilist_ids: list[int], *, by_seed: bool = False,
    wants_more: Callable[[list[dict]], bool] | None = None,
) -> list[dict] | dict[int, list[dict]]:
    rows = await get_anilist_seed_rows(token, anilist_ids, wants_more=wants_more)
    return rows if by_seed else [rec for recs in rows.values() for rec in recs]


async def get_anilist_seed_rows(
    token: str | None, anilist_ids: list[int], *, wants_more: Callable[[list[dict]], bool] | None = None,
) -> dict[int, list[dict]]:
    """Each seed's AniList recommendations.

    ``wants_more(items)`` asks for the seed's next page, e.g. when the user has already seen most of
    them. Pages are read until it says no or AniList runs out, and every page read is cached.
    """
    ids = list(dict.fromkeys(int(aid) for aid in anilist_ids))
    keys = {aid: f"anilist:{aid}" for aid in ids}
    state = {}
    for key, doc in cached_seed_docs(list(keys.values())).items():
        # Rows cached before paging used another page size, so their page numbers don't line up.
        if doc.get("per_page") == SEED_PAGE_SIZE:
            state[int(key.split(":", 1)[1])] = {"items": doc["items"], "pages": doc.get("pages", 1),
                                                "has_next": bool(doc.get("has_next"))}
    first = True
    while True:
        if first:
            due = [aid for aid in ids if aid not in state]
        else:
            due = [
                aid for aid in ids
                if wants_more and state[aid]["has_next"] and state[aid]["pages"] < MAX_SEED_PAGES
                and wants_more(state[aid]["items"])
            ]
        if not due:
            if first:
                # Every first page was cached already (by an earlier rebuild or another user);
                # still check whether any seed wants its next page.
                first = False
                continue
            break
        for start in range(0, len(due), 8):
            batch = due[start:start + 8]
            pages = {aid: state[aid]["pages"] + 1 if aid in state else 1 for aid in batch}
            try:
                with nullcontext() if first else continuation_pages():
                    fresh = await _fetch_anilist_seed_batch(token, batch, pages)
            except (anilist_api.AnilistRecommendationDeferred, httpx.HTTPError):
                if first:
                    raise
                # Later pages only add choice; keep what was read and continue next rebuild.
                return {aid: state[aid]["items"] for aid in ids}
            for aid, (items, has_next) in fresh.items():
                previous = state.get(aid, {}).get("items", []) if not first else []
                state[aid] = {"items": [*previous, *items], "pages": pages[aid], "has_next": has_next}
            save_seed_rows(
                {keys[aid]: state[aid]["items"] for aid in fresh},
                {keys[aid]: {"pages": state[aid]["pages"], "per_page": SEED_PAGE_SIZE,
                             "has_next": state[aid]["has_next"]} for aid in fresh},
            )
        first = False
    return {aid: state[aid]["items"] for aid in ids}


async def _fetch_anilist_seed_batch(
    token: str | None, anilist_ids: list[int], pages: dict[int, int] | None = None,
) -> dict[int, tuple[list[dict], bool]]:
    rec_fields = """
          rating
          media {
            id
          }
          mediaRecommendation {
            id
            idMal
            status
            title {
              english
              romaji
              native
              userPreferred
            }
            coverImage {
              large
              medium
            }
            bannerImage
            startDate {
              year
            }
            genres
            format
            duration
            episodes
            popularity
            averageScore
            description
          }
    """

    # Construct the query variables definition
    var_defs = ", ".join([f"$mediaId{i}: Int, $page{i}: Int" for i in range(len(anilist_ids))])

    # Construct the query fields (aliases)
    alias_queries = []
    for i in range(len(anilist_ids)):
        alias_queries.append(f"""
      page_{i}: Page(page: $page{i}, perPage: {SEED_PAGE_SIZE}) {{
        pageInfo {{ hasNextPage }}
        recommendations(mediaId: $mediaId{i}, sort: RATING_DESC) {{
          {rec_fields}
        }}
      }}
        """)

    query = f"""
    query ({var_defs}) {{
      {"".join(alias_queries)}
    }}
    """

    variables = {}
    for i, aid in enumerate(anilist_ids):
        variables[f"mediaId{i}"] = aid
        variables[f"page{i}"] = (pages or {}).get(aid, 1)

    res = await anilist_api._gql(token, query, variables)
    data = res.get("data") or {}
    rows = {}
    for index, aid in enumerate(anilist_ids):
        page = data.get(f"page_{index}") or {}
        items = page.get("recommendations")
        if not isinstance(items, list):
            raise anilist_api.AnilistRecommendationDeferred("Incomplete AniList recommendations response")
        rows[aid] = (items, bool((page.get("pageInfo") or {}).get("hasNextPage")) and bool(items))
    if res.get("errors"):
        raise anilist_api.AnilistRecommendationDeferred("AniList recommendation query returned errors")
    return rows
