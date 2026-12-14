import asyncio
from datetime import UTC, datetime, timedelta
from secrets import token_hex

from pymongo.errors import DuplicateKeyError

from .connection import db


def claim_write_lease(key: str, duration: int = 30, *, collection=None, key_field: str = "_id", database=None) -> str | None:
    now = datetime.now(UTC)
    owner = token_hex(16)
    detached = collection is None
    target = (db if database is None else database).get_collection("tracker_write_leases") if detached else collection
    owner_field, expiry_field = ("owner", "expires_at") if detached else ("lease_owner", "lease_until")
    try:
        target.update_one(
            {key_field: key, "$or": [{expiry_field: {"$exists": False}}, {expiry_field: {"$lte": now}}]},
            {"$set": {owner_field: owner, expiry_field: now + timedelta(seconds=duration)}},
            upsert=True,
        )
    except DuplicateKeyError:
        return None
    return owner


def release_write_lease(key: str, owner: str, *, collection=None, key_field: str = "_id", database=None) -> None:
    if collection is None:
        (db if database is None else database).get_collection("tracker_write_leases").delete_one({"_id": key, "owner": owner})
    else:
        collection.update_one(
            {key_field: key, "lease_owner": owner},
            {"$unset": {"lease_owner": "", "lease_until": ""}},
        )


def renew_write_lease(
    key: str, owner: str, duration: int, *, collection=None, key_field: str = "_id", database=None,
) -> bool:
    now = datetime.now(UTC)
    detached = collection is None
    target = (db if database is None else database).get_collection("tracker_write_leases") if detached else collection
    owner_field, expiry_field = ("owner", "expires_at") if detached else ("lease_owner", "lease_until")
    return bool(target.update_one(
        {key_field: key, owner_field: owner, expiry_field: {"$gt": now}},
        {"$set": {expiry_field: now + timedelta(seconds=duration)}},
    ).matched_count)


async def wait_for_write_lease(key: str, wait: float) -> str | None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + wait
    while True:
        owner = claim_write_lease(key)
        remaining = deadline - loop.time()
        if owner or remaining <= 0:
            return owner
        await asyncio.sleep(min(0.2, remaining))
