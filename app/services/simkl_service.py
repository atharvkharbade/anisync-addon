import asyncio
from enum import Enum

from app.api import simkl as simkl_api
from app.lib.log import get_logger
from app.services.simkl_auth import call_with_simkl_token
from app.services.simkl_membership import (
    SimklMembershipBusyError,
    SimklMembershipRateLimitError,
    get_simkl_membership,
)
from app.services.simkl_writes import SimklWriteBusyError, SimklWritePausedError, simkl_write_lease
from app.services.sync_result import TrackerResult

logger = get_logger("sync")


class UpdateStatus(Enum):
    OK = "SIMKL=OK"
    NULL = "SIMKL=NO_UPDATE"
    NOT_LIST = "SIMKL=NOT_LISTED"
    FAIL = "SIMKL=FAILED"


def _matching_items(items: list, ids: dict):
    for item in items:
        media = item.get("show") or item.get("anime") or item
        listed_ids = media.get("ids") or {}
        if any(str(listed_ids.get(key)) == str(value) for key, value in ids.items() if value):
            yield item


def matches_membership(items: list, ids: dict) -> bool:
    return next(_matching_items(items, ids), None) is not None


def is_completed_on_list(items: list, ids: dict) -> bool:
    return any(str(item.get("status") or "").lower() == "completed" for item in _matching_items(items, ids))


def rewatch_completed_enabled(user: dict) -> bool:
    """False when the user asked AniSync to leave completed shows alone."""
    return user.get("rewatch_completed", True) is not False


async def sync_simkl(
    user: dict,
    kitsu_id: str | None,
    mal_id: str | None,
    anilist_id: str | None,
    episode: int,
    content_type: str,
    sync_unlisted: bool,
    simkl_id: str | None = None,
    season: int = 1,
    total_episodes: int | None = None,
) -> UpdateStatus:
    result = await sync_simkl_result(
        user, kitsu_id, mal_id, anilist_id, episode, content_type, sync_unlisted,
        simkl_id=simkl_id, season=season, total_episodes=total_episodes,
    )
    return result.raw_status


async def sync_simkl_result(
    user: dict,
    kitsu_id: str | None,
    mal_id: str | None,
    anilist_id: str | None,
    episode: int,
    content_type: str,
    sync_unlisted: bool,
    simkl_id: str | None = None,
    season: int = 1,
    total_episodes: int | None = None,
    *,
    episodes: list[tuple[int, int]] | None = None,
    before_write=None,
    allow_rewatch: bool = True,
) -> TrackerResult:
    """Sync watch progress for a movie or show episode to Simkl."""
    user_id = user.get("uid")
    if user.get("simkl_token_expired"):
        logger.debug("Skipping Simkl sync: token is expired")
        return TrackerResult.from_status(UpdateStatus.FAIL, reason="token expired", skipped=True)

    from app.api.simkl import SimklTokenInvalidError

    token = user.get("simkl_access_token", "")
    if not token:
        logger.warning("Simkl token not found")
        return TrackerResult.from_status(UpdateStatus.FAIL, reason="not connected", skipped=True)

    from app.services.db.tokens import simkl_pause_until

    if simkl_pause_until(str(user_id)) is not None:
        logger.debug("Skipping Simkl sync_history: user is in Simkl 429 pause")
        return TrackerResult.from_status(UpdateStatus.FAIL, reason="rate limited", skipped=True)

    # If sync_unlisted is False, we check if the show exists in the user's Simkl watchlist.
    # With rewatches off, a show already completed on the list is left alone.
    if not sync_unlisted or not allow_rewatch:
        try:
            watchlist = await get_simkl_membership(user_id, token)
            ids = {"simkl": simkl_id, "mal": mal_id, "anilist": anilist_id, "kitsu": kitsu_id}
            if not allow_rewatch and is_completed_on_list(watchlist, ids):
                return TrackerResult("skipped", "completed, rewatch off")
            if not sync_unlisted and not matches_membership(watchlist, ids):
                logger.debug(
                    "Simkl sync skipped: item kitsu:%s / mal:%s / al:%s / simkl:%s not in user watchlist.",
                    kitsu_id,
                    mal_id,
                    anilist_id,
                    simkl_id,
                )
                return TrackerResult.from_status(UpdateStatus.NOT_LIST)
        except SimklMembershipRateLimitError:
            return TrackerResult.from_status(UpdateStatus.FAIL, reason="rate limited", skipped=True)
        except SimklMembershipBusyError:
            return TrackerResult.from_status(UpdateStatus.FAIL, reason="watchlist check in progress", skipped=True)
        except Exception as e:
            if isinstance(e, SimklTokenInvalidError):
                logger.warning("Simkl token invalid during watchlist check: %s", type(e).__name__)
                return TrackerResult.from_status(UpdateStatus.FAIL, reason="token rejected")
            logger.error("Failed to check Simkl watchlist: %s", type(e).__name__)
            return TrackerResult.from_status(UpdateStatus.FAIL, reason=f"error {type(e).__name__}")

    try:
        async def write_history(access_token):
            if before_write:
                before_write(access_token)
            return await simkl_api.sync_history(
                token=access_token, kitsu_id=kitsu_id, mal_id=mal_id, anilist_id=anilist_id,
                simkl_id=simkl_id, episode=episode, content_type=content_type, season=season,
                raise_on_failure=True, **({"episodes": episodes} if episodes is not None else {}),
            )

        async with simkl_write_lease(user):
            success = await call_with_simkl_token(user_id, write_history, token_hint=token)
        if success:
            logger.debug(
                "Simkl updated: kitsu=%s mal=%s al=%s simkl=%s ep=%d type=%s", kitsu_id, mal_id, anilist_id, simkl_id, episode, content_type
            )

            # Check if anime is completed
            is_completed = False
            if content_type == "movie":
                is_completed = episode >= 1
            else:
                effective_total = total_episodes
                if effective_total is None or effective_total <= 0:
                    try:
                        from app.services.db import get_user_anime_meta_status

                        meta = get_user_anime_meta_status(user_id, mal_id=mal_id, anilist_id=anilist_id, simkl_id=simkl_id)
                        if meta and meta.get("total_episodes"):
                            effective_total = int(meta["total_episodes"])
                    except Exception as meta_err:
                        logger.debug("Could not resolve total_episodes from cache for Simkl: %s", meta_err)

                if effective_total and effective_total > 0 and episode >= effective_total:
                    is_completed = True

            if is_completed:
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

                try:
                    # Simkl permits one POST per second per quota bucket.
                    await asyncio.sleep(1.1)
                    async def write_completed(access_token):
                        if before_write:
                            before_write(access_token)
                        return await simkl_api.add_to_list(
                            token=access_token, ids=ids, status="completed", content_type=content_type,
                        )

                    async with simkl_write_lease(user):
                        added = await call_with_simkl_token(user_id, write_completed, token_hint=token)
                    if added:
                        logger.debug("Simkl marked as completed: %s", ids)
                except SimklTokenInvalidError:
                    raise
                except (simkl_api.SimklRateLimitError, SimklWritePausedError):
                    logger.debug("Simkl add_to_list skipped: Simkl is paused (429)")
                except Exception as list_err:
                    logger.warning("Simkl add_to_list failed (best-effort): %s", list_err)

            return TrackerResult.from_status(UpdateStatus.OK)
        else:
            return TrackerResult.from_status(UpdateStatus.FAIL, reason="history update failed")
    except (simkl_api.SimklRateLimitError, SimklWritePausedError):
        return TrackerResult.from_status(UpdateStatus.FAIL, reason="rate limited", skipped=True)
    except SimklWriteBusyError:
        return TrackerResult("skipped", "busy")
    except Exception as e:
        if isinstance(e, SimklTokenInvalidError):
            logger.warning("Simkl token invalid during sync_history: %s", type(e).__name__)
            return TrackerResult.from_status(UpdateStatus.FAIL, reason="token rejected")
        logger.error("Failed to sync Simkl: %s", type(e).__name__)
        return TrackerResult.from_status(UpdateStatus.FAIL, reason=f"error {type(e).__name__}")

