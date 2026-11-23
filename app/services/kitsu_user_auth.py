import time
from collections.abc import Awaitable, Callable

from pymongo import ReturnDocument

from app.api.kitsu import KitsuTokenInvalidError
from app.services.db.kitsu_grants import grant_selector, grants, invalidate_kitsu_cache
from app.services.db.tokens import get_or_refresh_kitsu_token


class KitsuTokenUnavailableError(Exception):
    pass


def _strike(grant: dict) -> None:
    collection = grants()
    condition = {**grant_selector(grant), "token_expired": {"$ne": True}}
    counted = collection.find_one_and_update(
        condition,
        {"$inc": {"consecutive_auth_errors": 1}, "$set": {"last_auth_error_at": time.time()}},
        return_document=ReturnDocument.AFTER,
    )
    if counted and counted["consecutive_auth_errors"] >= 3:
        result = collection.update_one(
            {**condition, "consecutive_auth_errors": {"$gte": 3}},
            {
                "$set": {"token_expired": True, "expired_at": time.time(), "consecutive_auth_errors": 0},
                "$unset": {"last_auth_error_at": ""},
            },
        )
        if result.matched_count:
            invalidate_kitsu_cache(grant["_id"], grant["link_id"])


async def call_with_kitsu_token[T](
    user_id: str,
    fn: Callable[[str], Awaitable[T]],
    *,
    link_id: str,
    count_strikes: bool = True,
) -> T:
    grant = await get_or_refresh_kitsu_token(user_id, link_id=link_id)
    if not grant:
        raise KitsuTokenUnavailableError("Kitsu grant unavailable")
    try:
        result = await fn(grant["access_token"])
    except KitsuTokenInvalidError:
        grant = await get_or_refresh_kitsu_token(
            user_id,
            force=True,
            rejected_token=grant["access_token"],
            link_id=link_id,
            rejected_revision=grant["revision"],
        )
        if not grant:
            raise
        try:
            result = await fn(grant["access_token"])
        except KitsuTokenInvalidError:
            if count_strikes:
                _strike(grant)
            raise
    if count_strikes:
        grants().update_one(
            {**grant_selector(grant), "consecutive_auth_errors": {"$gt": 0}},
            {"$set": {"consecutive_auth_errors": 0}, "$unset": {"last_auth_error_at": ""}},
        )
    return result
