import asyncio
import logging
from enum import Enum

from app.api import simkl as simkl_api
from app.services.simkl_auth import call_with_simkl_token
from app.services.simkl_membership import (
    SimklMembershipBusyError,
    SimklMembershipRateLimitError,
    get_simkl_membership,
)
from app.services.sync_result import TrackerResult

logger = logging.getLogger("anisync")


class UpdateStatus(Enum):
    OK = "SIMKL=OK"
    NULL = "SIMKL=NO_UPDATE"
    NOT_LIST = "SIMKL=NOT_LISTED"
    FAIL = "SIMKL=FAILED"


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
) -> TrackerResult:
    """Sync watch progress for a movie or show episode to Simkl."""
    user_id = user.get("uid")
    if user.get("simkl_token_expired"):
        logger.debug("Skipping Simkl sync for user %s: token is expired", user_id)
        return TrackerResult.from_status(UpdateStatus.FAIL, reason="token expired", skipped=True)

    from app.api.simkl import SimklTokenInvalidError

    token = user.get("simkl_access_token", "")
    if not token:
        logger.warning("Simkl token not found for user %s", user_id)
        return TrackerResult.from_status(UpdateStatus.FAIL, reason="not connected", skipped=True)

    # If sync_unlisted is False, we check if the show exists in the user's Simkl watchlist.
    if not sync_unlisted:
        try:
            watchlist = await get_simkl_membership(user_id, token)
            found = False
            for item in watchlist:
                # Resolve ids dictionary
                if "show" in item and isinstance(item["show"], dict):
                    show_ids = item["show"].get("ids") or {}
                elif "anime" in item and isinstance(item["anime"], dict):
                    show_ids = item["anime"].get("ids") or {}
                else:
                    show_ids = item.get("ids") or {}

                # Match against any of the provided IDs
                if simkl_id and str(show_ids.get("simkl")) == str(simkl_id):
                    found = True
                    break
                if mal_id and str(show_ids.get("mal")) == str(mal_id):
                    found = True
                    break
                if anilist_id and str(show_ids.get("anilist")) == str(anilist_id):
                    found = True
                    break
                if kitsu_id and str(show_ids.get("kitsu")) == str(kitsu_id):
                    found = True
                    break

            if not found:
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
                logger.warning("Simkl token invalid during watchlist check for user %s: %s", user_id, e)
                return TrackerResult.from_status(UpdateStatus.FAIL, reason="token rejected")
            logger.error("Failed to check Simkl watchlist: %s", e)
            return TrackerResult.from_status(UpdateStatus.FAIL, reason=f"error {type(e).__name__}")

    try:
        # Perform the history update to Simkl
        success = await call_with_simkl_token(
            user_id,
            lambda access_token: simkl_api.sync_history(
                token=access_token,
                kitsu_id=kitsu_id,
                mal_id=mal_id,
                anilist_id=anilist_id,
                simkl_id=simkl_id,
                episode=episode,
                content_type=content_type,
                season=season,
                raise_on_failure=True,
            ),
            token_hint=token,
        )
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
                    added = await call_with_simkl_token(
                        user_id,
                        lambda access_token: simkl_api.add_to_list(
                            token=access_token, ids=ids, status="completed", content_type=content_type,
                        ),
                        token_hint=token,
                    )
                    if added:
                        logger.debug("Simkl marked as completed: %s", ids)
                except SimklTokenInvalidError:
                    raise
                except Exception as list_err:
                    logger.warning("Simkl add_to_list failed (best-effort): %s", list_err)

            return TrackerResult.from_status(UpdateStatus.OK)
        else:
            return TrackerResult.from_status(UpdateStatus.FAIL, reason="history update failed")
    except Exception as e:
        if isinstance(e, SimklTokenInvalidError):
            logger.warning("Simkl token invalid during sync_history for user %s: %s", user_id, e)
            return TrackerResult.from_status(UpdateStatus.FAIL, reason="token rejected")
        logger.error("Failed to sync Simkl: %s", e)
        return TrackerResult.from_status(UpdateStatus.FAIL, reason=f"error {type(e).__name__}")

