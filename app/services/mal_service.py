from datetime import date
from enum import Enum

from app.api import mal as mal_api
from app.lib.log import get_logger
from app.services.sync_result import TrackerResult

logger = get_logger("sync")


class UpdateStatus(Enum):
    OK = "MAL=OK"
    NULL = "MAL=NO_UPDATE"
    NOT_LIST = "MAL=NOT_LISTED"
    FAIL = "MAL=FAILED"


def _resolve_new_status(
    current_status: str,
    current_episode: int,
    watched_episodes: int,
    total_episodes: int,
    is_rewatching: bool = False,
    *,
    allow_rewatch: bool = True,
) -> str | None:
    # Allow any listed status including "completed" re-watch edge cases
    if not current_status:
        return None

    # With rewatches off, a completed entry is never reopened (matches Kitsu).
    if not allow_rewatch and current_status == "completed" and not is_rewatching:
        return None

    # Start/restart rewatch (ignore movies/single-episodes to prevent infinite loops)
    if allow_rewatch and total_episodes != 1 and (current_status == "completed" or (is_rewatching and watched_episodes == total_episodes)) and current_episode == 1:
        return "watching"

    # Already at this episode or further — no regression
    if current_episode <= watched_episodes:
        return None
    # Last episode — mark completed
    if total_episodes > 0 and current_episode >= total_episodes:
        return "completed"
    # Otherwise keep/set watching
    return "watching"


def _watch_dates(
    list_status: dict | None,
    current_episode: int,
    total_episodes: int,
) -> tuple[str, str]:
    today = date.today().strftime("%Y-%m-%d")
    start_date, finish_date = "", ""

    if list_status:
        if list_status.get("is_rewatching"):
            return "", ""
        start_date = list_status.get("start_date") or ""
        finish_date = list_status.get("finish_date") or ""

    watched_episodes = (list_status or {}).get("num_episodes_watched") or 0
    is_finishing = total_episodes > 0 and current_episode >= total_episodes

    if not start_date and (current_episode == 1 or (is_finishing and watched_episodes == 0)):
        start_date = today
    if not finish_date and is_finishing:
        finish_date = today

    return start_date, finish_date


async def sync_mal(user: dict, mal_id: str, episode: int, sync_unlisted: bool) -> UpdateStatus:
    result = await sync_mal_result(user, mal_id, episode, sync_unlisted)
    return result.raw_status


async def sync_mal_result(
    user: dict, mal_id: str, episode: int, sync_unlisted: bool, *, allow_rewatch=True, before_write=None
) -> TrackerResult:
    user_id = user.get("uid")
    if user.get("mal_token_expired"):
        logger.debug("Skipping MAL sync: token is expired")
        return TrackerResult.from_status(UpdateStatus.FAIL, reason="token expired", skipped=True)

    from app.api.mal import MalTokenInvalidError
    from app.services.db import get_or_refresh_mal_token, handle_invalid_mal_token, reset_mal_error_counter

    token = await get_or_refresh_mal_token(user_id)
    if not token:
        logger.warning("MAL sync skipped: No valid token available")
        return TrackerResult.from_status(UpdateStatus.FAIL, reason="no usable token", skipped=True)

    try:
        anime = await mal_api.get_anime_details(token, mal_id)
        reset_mal_error_counter(user_id, expected_token=token)
    except Exception as e:
        if isinstance(e, MalTokenInvalidError):
            logger.warning("MAL token invalid during get_anime_details: %s", type(e).__name__)
            handle_invalid_mal_token(user_id, expected_token=token)
            return TrackerResult.from_status(UpdateStatus.FAIL, reason="token rejected")
        logger.warning("MAL get_anime_details failed: %s", type(e).__name__)
        return TrackerResult.from_status(UpdateStatus.FAIL, reason=f"error {type(e).__name__}")

    title = anime.get("title")
    total_episodes = anime.get("num_episodes") or 0
    list_status = anime.get("my_list_status")
    current_status = list_status.get("status", "") if list_status else ""
    watched_episodes = list_status.get("num_episodes_watched", 0) if list_status else 0
    is_rewatching = list_status.get("is_rewatching", False) if list_status else False
    num_times_rewatched = list_status.get("num_times_rewatched", 0) if list_status else 0

    logger.debug(
        "MAL sync: id=%s ep=%d watched=%d status=%s total=%d is_rewatching=%s rewatch_count=%d",
        mal_id,
        episode,
        watched_episodes,
        current_status,
        total_episodes,
        is_rewatching,
        num_times_rewatched,
    )

    if not current_status and not sync_unlisted:
        return TrackerResult.from_status(UpdateStatus.NOT_LIST, title=title)

    if not current_status and sync_unlisted:
        current_status = "watching"

    new_status = _resolve_new_status(
        current_status, episode, watched_episodes, total_episodes,
        is_rewatching=is_rewatching, allow_rewatch=allow_rewatch,
    )
    if not new_status:
        logger.debug("MAL no update needed: ep=%d already watched=%d", episode, watched_episodes)
        return TrackerResult.from_status(UpdateStatus.NULL, title=title)

    start_date, finish_date = _watch_dates(list_status, episode, total_episodes)

    # Rewatching logic
    send_is_rewatching = None
    send_num_times_rewatched = None
    if (allow_rewatch and current_status == "completed" and episode == 1) or is_rewatching:
        if new_status == "completed":
            send_is_rewatching = False
            send_num_times_rewatched = num_times_rewatched + 1
        else:
            send_is_rewatching = True

    try:
        if before_write:
            before_write(token)
        await mal_api.update_watch_status(
            token,
            mal_id,
            episode,
            new_status,
            start_date,
            finish_date,
            is_rewatching=send_is_rewatching,
            num_times_rewatched=send_num_times_rewatched,
        )
        reset_mal_error_counter(user_id, expected_token=token)
        logger.debug("MAL updated: id=%s ep=%d status=%s", mal_id, episode, new_status)
        return TrackerResult.from_status(UpdateStatus.OK, title=title)
    except Exception as e:
        if isinstance(e, MalTokenInvalidError):
            logger.warning("MAL token invalid during update_watch_status: %s", type(e).__name__)
            handle_invalid_mal_token(user_id, expected_token=token)
            return TrackerResult.from_status(UpdateStatus.FAIL, reason="token rejected")
        logger.warning("MAL update_watch_status failed: %s", type(e).__name__)
        return TrackerResult.from_status(UpdateStatus.FAIL, reason=f"error {type(e).__name__}", title=title)

