import asyncio
from datetime import UTC, datetime, timedelta
from functools import cache
from hashlib import sha256
from secrets import token_hex

import httpx
from pymongo.errors import DuplicateKeyError, PyMongoError

from app.api import simkl as simkl_api
from app.lib.log import get_logger
from app.lib.simkl_credentials import simkl_version_for_token
from app.services.db.connection import db
from app.services.simkl_auth import call_with_simkl_token

SIMKL_MEMBERSHIP_COLLECTION = "simkl_membership_cache"
_collection = db.get_collection(SIMKL_MEMBERSHIP_COLLECTION)
_FRESH_FOR = timedelta(seconds=60)
_CLAIM_FOR = timedelta(seconds=10)
logger = get_logger("sync")


class SimklMembershipBusyError(Exception):
    pass


class SimklMembershipRateLimitError(Exception):
    pass


_ID_KEYS = ("simkl", "mal", "anilist", "kitsu")
# 2: entries also keep the list status (for "leave completed shows alone").
_FORMAT = 2


@cache
def _ensure_indexes() -> None:
    # Entries for users who stop syncing are dropped after a month.
    _collection.create_index("checked_at", expireAfterSeconds=30 * 24 * 3600)


def clear_simkl_membership(uid: str) -> None:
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


def _fresh(entry: dict, now: datetime, fingerprint: str) -> bool:
    checked_at = entry.get("checked_at")
    return (
        entry.get("token_fingerprint") == fingerprint
        and entry.get("format") == _FORMAT
        and "items" in entry and checked_at is not None and checked_at > now - _FRESH_FOR
    )


async def _load_membership(token: str, entry: dict) -> tuple[str | None, list]:
    try:
        activities = await simkl_api.get_activities(token)
        timestamp = activities["anime"]["all"]
        if not isinstance(timestamp, str) or not timestamp:
            raise ValueError("Missing Simkl anime activity timestamp")
    except httpx.HTTPStatusError as error:
        if error.response.status_code == 429:
            raise SimklMembershipRateLimitError from error
        timestamp = None
    except simkl_api.SimklTokenInvalidError:
        if simkl_version_for_token(token) == "v2":
            raise
        timestamp = None
    except simkl_api.SimklScopeError:
        raise
    except (httpx.RequestError, ValueError, TypeError, KeyError):
        timestamp = None

    if (
        timestamp is not None and timestamp == entry.get("activities_all")
        and entry.get("format") == _FORMAT and "items" in entry
    ):
        return timestamp, entry["items"]
    return timestamp, await simkl_api.get_user_anime_list(token)


async def get_simkl_membership(uid: str, token_hint: str) -> list:
    """Fetch once per user across workers, then share the result for a minute."""
    now = datetime.now(UTC).replace(tzinfo=None)
    key = {"_id": uid}
    owner = token_hex(16)
    fingerprint = sha256(token_hint.encode()).hexdigest()
    try:
        _ensure_indexes()
        entry = _collection.find_one(key) or {}
        if _fresh(entry, now, fingerprint):
            return entry["items"]
        _collection.update_one(
            {
                **key,
                "$and": [
                    {"$or": [
                        {"checked_at": {"$exists": False}}, {"checked_at": {"$lte": now - _FRESH_FOR}},
                        {"token_fingerprint": {"$ne": fingerprint}}, {"format": {"$ne": _FORMAT}},
                    ]},
                    {"$or": [{"claim_until": {"$exists": False}}, {"claim_until": {"$lte": now}}]},
                ],
            },
            {"$set": {"uid": uid, "claim_owner": owner, "claim_until": now + _CLAIM_FOR}},
            upsert=True,
        )
    except DuplicateKeyError:
        for _ in range(10):
            entry = _collection.find_one(key) or {}
            if _fresh(entry, now, fingerprint):
                return entry["items"]
            if not entry.get("claim_owner"):
                break
            await asyncio.sleep(0.2)
        raise SimklMembershipBusyError from None
    except PyMongoError as error:
        logger.warning("Simkl membership cache unavailable: %s", type(error).__name__)
        return _compact(await call_with_simkl_token(uid, simkl_api.get_user_anime_list, token_hint=token_hint))

    claim = {**key, "claim_owner": owner}
    try:
        # Read again in case a predecessor finished between the stale read and the claim.
        entry = _collection.find_one(claim) or {}
        async def load(token: str):
            actual = sha256(token.encode()).hexdigest()
            previous = entry if entry.get("token_fingerprint") == actual else {}
            timestamp, items = await _load_membership(token, previous)
            return timestamp, items, actual

        timestamp, items, actual_fingerprint = await call_with_simkl_token(uid, load, token_hint=token_hint)
        items = _compact(items)
        try:
            _collection.update_one(
                claim,
                {
                    "$set": {
                        "activities_all": timestamp,
                        "items": items,
                        "format": _FORMAT,
                        "token_fingerprint": actual_fingerprint,
                        "checked_at": datetime.now(UTC).replace(tzinfo=None),
                    }
                },
            )
        except PyMongoError as error:
            logger.warning("Could not cache Simkl membership: %s", type(error).__name__)
        return items
    finally:
        try:
            _collection.update_one(claim, {"$unset": {"claim_owner": "", "claim_until": ""}})
        except PyMongoError as error:
            logger.warning("Could not release Simkl membership claim: %s", type(error).__name__)
