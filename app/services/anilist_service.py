from datetime import UTC, datetime
from enum import Enum

from app.api import anilist as al_api
from app.lib.log import get_logger
from app.services.sync_result import TrackerResult

logger = get_logger("sync")


class UpdateStatus(Enum):
    OK = "ANILIST=OK"
    NULL = "ANILIST=NO_UPDATE"
    NOT_LIST = "ANILIST=NOT_LISTED"
    FAIL = "ANILIST=FAILED"


async def sync_anilist(user: dict, anilist_id: str, episode: int, sync_unlisted: bool) -> UpdateStatus:
    result = await sync_anilist_result(user, anilist_id, episode, sync_unlisted)
    return result.raw_status


async def sync_anilist_result(
    user: dict, anilist_id: str, episode: int, sync_unlisted: bool, *, allow_rewatch=True, before_write=None
) -> TrackerResult:
    if user.get("anilist_token_expired"):
        logger.debug("Skipping AniList sync: token is expired")
        return TrackerResult.from_status(UpdateStatus.FAIL, reason="token expired", skipped=True)

    from app.services.db import is_anilist_in_cooldown, reset_anilist_error_counter
    if is_anilist_in_cooldown(user):
        logger.debug("Skipping AniList sync due to temporary auth error cooldown")
        return TrackerResult.from_status(UpdateStatus.FAIL, reason="temporary auth cooldown", skipped=True)

    token = user.get("anilist_token", "")
    try:
        media = await al_api.get_media_status(token, int(anilist_id), use_cache=False)
    except al_api.AnilistTokenInvalidError as e:
        logger.warning("AniList token invalid during get_media_status: %s", type(e).__name__)
        from app.services.db import handle_invalid_anilist_token
        handle_invalid_anilist_token(user.get("uid"), expected_token=token)
        return TrackerResult.from_status(UpdateStatus.FAIL, reason="token rejected")
    except Exception as e:
        logger.warning("AniList get_media_status failed: %s", type(e).__name__)
        return TrackerResult.from_status(UpdateStatus.FAIL, reason=f"error {type(e).__name__}")

    if not media:
        logger.warning("AniList returned no media for anilist_id=%s (deleted or invalid)", anilist_id)
        return TrackerResult.from_status(UpdateStatus.FAIL, reason="media not found")

    if user.get("anilist_consecutive_auth_errors", 0) > 0:
        reset_anilist_error_counter(user.get("uid"), expected_token=token)

    titles = media.get("title")
    title = (titles.get("english") or titles.get("romaji")) if isinstance(titles, dict) else titles
    total_episodes = media.get("episodes") or 0
    list_entry = media.get("mediaListEntry")
    current_al_status = list_entry.get("status", "") if list_entry else ""
    progress = list_entry.get("progress", 0) if list_entry else 0
    repeat = list_entry.get("repeat", 0) if list_entry else 0

    logger.debug(
        "AniList sync: id=%s ep=%d progress=%d status=%s total=%d repeat=%d",
        anilist_id,
        episode,
        progress,
        current_al_status,
        total_episodes,
        repeat,
    )

    if not list_entry and not sync_unlisted:
        return TrackerResult.from_status(UpdateStatus.NOT_LIST, title=title)

    # With rewatches off, a completed entry is never reopened (matches Kitsu).
    if not allow_rewatch and current_al_status == "COMPLETED":
        return TrackerResult.from_status(UpdateStatus.NULL, title=title)

    # Determine if we are starting a new rewatch or in the middle of one (ignore movies)
    is_rewatching = (current_al_status == "REPEATING") or (allow_rewatch and current_al_status == "COMPLETED" and episode == 1 and total_episodes != 1)

    # Bypass the regression check if we are explicitly resetting/starting a rewatch
    is_starting_rewatch = allow_rewatch and (total_episodes != 1) and (
        (current_al_status == "COMPLETED" and episode == 1) or
        (current_al_status == "REPEATING" and episode == 1 and progress == total_episodes)
    )

    if not is_starting_rewatch:
        # No regression
        if episode <= progress:
            logger.debug("AniList no update needed: ep=%d already at progress=%d", episode, progress)
            return TrackerResult.from_status(UpdateStatus.NULL, title=title)

    # Determine new status & repeat count
    media_format = (media.get("format") or "").upper()
    is_movie_format = media_format == "MOVIE" or (media_format in ["SPECIAL", "OVA"] and total_episodes <= 1)
    is_completed = bool((total_episodes and episode >= total_episodes) or (is_movie_format and episode >= 1))

    send_repeat = None
    if is_rewatching:
        if is_completed:
            new_status = "COMPLETED"
            send_repeat = repeat + 1
        else:
            new_status = "REPEATING"
    else:
        if is_completed:
            new_status = "COMPLETED"
        else:
            new_status = "CURRENT"

    send_started_at = None
    started_at = list_entry.get("startedAt") if isinstance(list_entry, dict) else None
    if (
        new_status == "COMPLETED"
        and not is_rewatching
        and progress == 0
        and not (isinstance(started_at, dict) and started_at.get("year"))
    ):
        today = datetime.now(UTC).date()
        send_started_at = {"year": today.year, "month": today.month, "day": today.day}

    try:
        if before_write:
            before_write(token)
        save_kwargs = {"repeat": send_repeat}
        if send_started_at is not None:
            save_kwargs["started_at"] = send_started_at
        await al_api.save_entry(token, int(anilist_id), episode, new_status, **save_kwargs)
        logger.debug("AniList updated: id=%s ep=%d status=%s repeat=%s", anilist_id, episode, new_status, send_repeat)
        if user.get("anilist_consecutive_auth_errors", 0) > 0:
            reset_anilist_error_counter(user.get("uid"), expected_token=token)
        return TrackerResult.from_status(UpdateStatus.OK, title=title)
    except al_api.AnilistTokenInvalidError as e:
        logger.warning("AniList token invalid during save_entry: %s", type(e).__name__)
        from app.services.db import handle_invalid_anilist_token
        handle_invalid_anilist_token(user.get("uid"), expected_token=token)
        return TrackerResult.from_status(UpdateStatus.FAIL, reason="token rejected")
    except Exception as e:
        logger.warning("AniList save_entry failed: %s", type(e).__name__)
        return TrackerResult.from_status(UpdateStatus.FAIL, reason=f"error {type(e).__name__}", title=title)
