import asyncio
from datetime import UTC, datetime, timedelta
from secrets import token_hex

from pymongo.errors import DuplicateKeyError

from .connection import db


def claim_write_lease(key: str) -> str | None:
    now = datetime.now(UTC)
    owner = token_hex(16)
    try:
        db.get_collection("tracker_write_leases").update_one(
            {"_id": key, "expires_at": {"$lte": now}},
            {"$set": {"owner": owner, "expires_at": now + timedelta(seconds=30)}},
            upsert=True,
        )
    except DuplicateKeyError:
        return None
    return owner


def release_write_lease(key: str, owner: str) -> None:
    db.get_collection("tracker_write_leases").delete_one({"_id": key, "owner": owner})


async def wait_for_write_lease(key: str, wait: float) -> str | None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + wait
    while True:
        owner = claim_write_lease(key)
        remaining = deadline - loop.time()
        if owner or remaining <= 0:
            return owner
        await asyncio.sleep(min(0.2, remaining))
