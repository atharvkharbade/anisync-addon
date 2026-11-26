from datetime import UTC, datetime, timedelta
from functools import cache
from secrets import token_hex

from pymongo.errors import DuplicateKeyError, PyMongoError

from app.lib.log import get_logger

from .connection import db

logger = get_logger("sync")


_collection = db.get_collection("scrobble_debounce")
_DEBOUNCE_WINDOW = timedelta(seconds=5)


@cache
def _ensure_indexes() -> None:
    _collection.create_index([("canonical_uid", 1), ("content_id", 1), ("episode", 1)], unique=True)
    _collection.create_index("claimed_at", expireAfterSeconds=60)


def claim_scrobble(uid: str, content_id: str, episode: int) -> str | None:
    """Return an owner token if allowed to proceed, or None if already claimed."""
    owner = token_hex(16)
    key = {"canonical_uid": uid, "content_id": content_id, "episode": episode}
    try:
        _ensure_indexes()
        now = datetime.now(UTC)
        try:
            _collection.update_one(
                {**key, "claimed_at": {"$lte": now - _DEBOUNCE_WINDOW}},
                {"$set": {"claimed_at": now, "owner": owner}},
                upsert=True,
            )
        except DuplicateKeyError:
            return None
    except PyMongoError as error:
        logger.warning("Scrobble debounce unavailable: %s", type(error).__name__)
    return owner


def release_scrobble(uid: str, content_id: str, episode: int, owner: str) -> None:
    try:
        _collection.delete_one({"canonical_uid": uid, "content_id": content_id, "episode": episode, "owner": owner})
    except PyMongoError as error:
        logger.warning("Could not release scrobble debounce claim: %s", type(error).__name__)
