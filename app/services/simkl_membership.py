"""Which shows are on the user's Simkl lists, for the sync checks. Read from the shared library cache."""
from pymongo.errors import PyMongoError

from app.lib.log import get_logger
from app.services.db.connection import db
from app.services.simkl_library import (
    SIMKL_LIBRARY_COLLECTION,
    SimklLibraryBusyError,
    SimklLibraryRateLimitError,
    clear_simkl_library,
    get_simkl_library,
)

# The old per-user membership cache; still cleared so leftovers go with the account.
SIMKL_MEMBERSHIP_COLLECTION = "simkl_membership_cache"
_collection = db.get_collection(SIMKL_MEMBERSHIP_COLLECTION)
logger = get_logger("sync")

__all__ = [
    "SIMKL_LIBRARY_COLLECTION", "SIMKL_MEMBERSHIP_COLLECTION", "SimklMembershipBusyError",
    "SimklMembershipRateLimitError", "clear_simkl_membership", "get_simkl_membership",
]


class SimklMembershipBusyError(Exception):
    pass


class SimklMembershipRateLimitError(Exception):
    pass


_ID_KEYS = ("simkl", "mal", "anilist", "kitsu")


def clear_simkl_membership(uid: str) -> None:
    clear_simkl_library(uid)
    try:
        _collection.delete_one({"_id": uid})
    except PyMongoError as error:
        logger.warning("Could not clear Simkl membership cache: %s", type(error).__name__)


def _compact(items: list) -> list:
    """Keep only the ids needed for membership checks; full list entries can be large."""
    compact = []
    for item in items or []:
        if not isinstance(item, dict):
            continue
        media = item.get("show") if isinstance(item.get("show"), dict) else item.get("anime")
        ids = (media if isinstance(media, dict) else item).get("ids") or {}
        kept = {key: ids[key] for key in _ID_KEYS if ids.get(key) is not None}
        if kept:
            entry = {"ids": kept}
            if isinstance(item.get("status"), str):
                entry["status"] = item["status"]
            compact.append(entry)
    return compact


async def get_simkl_membership(uid: str, token_hint: str) -> list:
    """Ids and status of every show on the user's Simkl lists, from the shared library cache."""
    try:
        return _compact(await get_simkl_library(uid, token_hint))
    except SimklLibraryRateLimitError as error:
        raise SimklMembershipRateLimitError from error
    except SimklLibraryBusyError as error:
        raise SimklMembershipBusyError from error
