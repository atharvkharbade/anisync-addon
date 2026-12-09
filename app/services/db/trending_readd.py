"""One-time fix: put Trending back for users whose saves dropped it.

Before 6a the configure page had no Trending checkbox, so every save removed
``anisync_trending`` from ``catalogs``. Users who still have another discovery row
enabled get Trending back, placed after the discovery row that precedes it in the
default order (or before the first discovery row they have).
"""

from datetime import UTC, datetime, timedelta

from pymongo.errors import DuplicateKeyError

from app.lib.catalog_defaults import DISCOVERY_CATALOG_IDS
from app.lib.log import get_logger
from app.services.db import db, users_collection

logger = get_logger("catalog")

MIGRATION_ID = "v1_6_trending_readd"
TRENDING = "anisync_trending"
_BEFORE = DISCOVERY_CATALOG_IDS[: DISCOVERY_CATALOG_IDS.index(TRENDING)]


def with_trending(catalogs: list) -> list | None:
    """The catalog list with Trending inserted, or None when the user needs no change."""
    if TRENDING in catalogs or not set(DISCOVERY_CATALOG_IDS) & set(catalogs):
        return None
    result = list(catalogs)
    anchors = [i for i, cat in enumerate(result) if cat in _BEFORE]
    if anchors:
        result.insert(max(anchors) + 1, TRENDING)
    else:
        first = min(i for i, cat in enumerate(result) if cat in DISCOVERY_CATALOG_IDS)
        result.insert(first, TRENDING)
    return result


def run_trending_readd() -> int:
    migrations = db.get_collection("migrations")
    now = datetime.now(UTC)
    try:
        migrations.insert_one({"id": MIGRATION_ID, "status": "running", "started_at": now})
    except DuplicateKeyError:
        # A run left "running" by a stopped worker is resumed; the scan is idempotent.
        reclaimed = migrations.update_one(
            {"id": MIGRATION_ID, "status": "running", "started_at": {"$lt": now - timedelta(minutes=30)}},
            {"$set": {"started_at": now}},
        )
        if not reclaimed.modified_count:
            return 0
    fixed = 0
    query = {"catalogs": {"$type": "array", "$nin": [TRENDING], "$in": list(DISCOVERY_CATALOG_IDS)}}
    for user in users_collection.find(query, {"catalogs": 1}):
        updated = with_trending(user["catalogs"])
        if updated is None:
            continue
        # Conditional on the list we read, so a concurrent save wins.
        result = users_collection.update_one(
            {"_id": user["_id"], "catalogs": user["catalogs"]}, {"$set": {"catalogs": updated}}
        )
        fixed += result.modified_count
    migrations.update_one(
        {"id": MIGRATION_ID}, {"$set": {"status": "done", "fixed": fixed, "finished_at": datetime.now(UTC)}}
    )
    logger.info("Trending re-added for %d users", fixed)
    return fixed
