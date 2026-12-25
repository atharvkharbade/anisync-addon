import time
from collections.abc import Awaitable, Callable

from app.api.kitsu import KitsuTokenInvalidError
from app.services.db.kitsu_grants import grant_selector, grants, invalidate_kitsu_cache
from app.services.db.tokens import MAX_STRIKES, get_or_refresh_kitsu_token, is_same_failure
from app.services.db.users import observed_user_fields


class KitsuTokenUnavailableError(Exception):
    pass


def _strike(grant: dict) -> None:
    """Count one rejection of this grant; the third marks it expired. Same rules as the other trackers."""
    collection = grants()
    condition = {**grant_selector(grant), "token_expired": {"$ne": True}}
    current = collection.find_one(condition, {"consecutive_auth_errors": 1, "last_auth_error_at": 1})
    if not current or is_same_failure(current.get("last_auth_error_at")):
        return
    strikes = (current.get("consecutive_auth_errors") or 0) + 1
    # Parallel rejections read the same values, so only the first one is written.
    condition.update(observed_user_fields(current, ("consecutive_auth_errors", "last_auth_error_at")))
    now = time.time()
    if strikes < MAX_STRIKES:
        collection.update_one(condition, {"$set": {"consecutive_auth_errors": strikes, "last_auth_error_at": now}})
        return
    result = collection.update_one(
        condition,
        {
            "$set": {"token_expired": True, "expired_at": now, "consecutive_auth_errors": 0},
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
