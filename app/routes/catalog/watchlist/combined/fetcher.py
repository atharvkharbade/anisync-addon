import asyncio

from app.api import anilist as anilist_api
from app.api.kitsu import LibraryResult
from app.lib.log import get_logger

from ..common import (
    get_cached_anilist_user_anime_list,
    get_cached_mal_user_anime_list,
    get_cached_simkl_user_anime_list,
)
from ..kitsu import get_cached_kitsu_library

logger = get_logger("catalog")


async def fetch_combined_kitsu_list(user, link_id, status) -> LibraryResult:
    if not link_id or not status:
        return LibraryResult([], complete=True)
    try:
        return await get_cached_kitsu_library(user, link_id, status)
    except Exception as error:
        logger.warning("Could not fetch combined Kitsu list for %s: %s", status, type(error).__name__)
        return LibraryResult([], complete=False)


async def fetch_combined_tracker_lists(
    user,
    user_id,
    mal_enabled,
    anilist_enabled,
    simkl_enabled,
    mal_status,
    al_status,
    simkl_status,
    *,
    fetch_status: dict | None = None,
) -> tuple[list, list, list]:
    """
    Fetches user anime lists from MAL, AniList, and Simkl in parallel.
    Handles credential verification, viewer ID retrieval, and token expiration.
    Returns: (mal_entries, anilist_entries, simkl_entries)
    """
    mal_entries = []
    anilist_entries = []
    simkl_entries = []
    mal_ok = False
    anilist_ok = False

    async def fetch_mal():
        nonlocal mal_entries, mal_ok
        if mal_enabled and mal_status:
            try:
                from app.services.db import get_or_refresh_mal_token

                mal_token = await get_or_refresh_mal_token(user.get("uid") or user_id)
                if mal_token:
                    mal_entries = await get_cached_mal_user_anime_list(user_id, mal_token, mal_status)
                    mal_ok = True
            except Exception as ex:
                logger.warning("Combined: Failed to fetch MAL list for %s: %s", mal_status, type(ex).__name__)

    async def fetch_al():
        nonlocal anilist_entries, anilist_ok
        if anilist_enabled and al_status:
            try:
                anilist_uid = user.get("anilist_id")
                if anilist_uid:
                    anilist_uid = int(anilist_uid)
                else:
                    viewer = await anilist_api.get_viewer(user["anilist_token"])
                    anilist_uid = int(viewer["id"])
                    user["anilist_id"] = str(anilist_uid)
                    from app.services.db import update_user_fields

                    update_user_fields(user.get("uid") or user_id, {"anilist_id": str(anilist_uid)})

                statuses = [al_status]
                if al_status == "CURRENT":
                    statuses.append("REPEATING")

                for stat in statuses:
                    collection = await get_cached_anilist_user_anime_list(
                        user_id, user["anilist_token"], anilist_uid=anilist_uid, status=stat
                    )
                    lists = collection.get("lists", [])
                    for user_list in lists:
                        anilist_entries.extend(user_list.get("entries", []))
                anilist_ok = True
            except anilist_api.AnilistTokenInvalidError as ex:
                # The viewer lookup doesn't count its own rejection; a list one was just counted, so this adds nothing.
                from app.services.db import handle_invalid_anilist_token

                handle_invalid_anilist_token(user_id, expected_token=user["anilist_token"])
                logger.warning("AniList token invalid during combined list fetch: %s", type(ex).__name__)
            except Exception as ex:
                logger.warning("Combined: Failed to fetch AniList list for %s: %s", al_status, type(ex).__name__)

    async def fetch_simkl():
        nonlocal simkl_entries
        if simkl_enabled and simkl_status:
            try:
                simkl_entries = await get_cached_simkl_user_anime_list(user_id, user["simkl_access_token"], simkl_status)
            except Exception as ex:
                logger.warning("Combined: Failed to fetch Simkl list for %s: %s", simkl_status, type(ex).__name__)

    await asyncio.gather(fetch_mal(), fetch_al(), fetch_simkl())
    if fetch_status is not None:
        fetch_status["primary_ok"] = mal_ok or anilist_ok
    return mal_entries, anilist_entries, simkl_entries
