"""Coalesce Stremio collection writes across AniSync workers."""
import asyncio
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from json import dumps
from secrets import token_hex

from app.api import stremio
from app.lib.addon_url import owns_manifest_url
from app.lib.log import get_logger
from app.routes.manifest.builder import MANIFEST, filter_user_catalogs
from app.services.db.playback_grants import exact_user, expire, grants, selector
from app.services.db.write_leases import claim_write_lease, release_write_lease

logger = get_logger("recs")
INTERVAL = timedelta(hours=1)
_tasks: set[asyncio.Task] = set()


def _digest(items: list[dict]) -> str:
    # JSON object key order is irrelevant, array order is preserved.
    return sha256(dumps(items, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _matches(addon: dict, user: dict) -> bool:
    manifest = addon.get("manifest")
    return (
        isinstance(manifest, dict)
        and manifest.get("id") == MANIFEST["id"]
        and owns_manifest_url(addon.get("transportUrl"), user, stremio_scheme=True)
    )


async def _push(grant: dict, user: dict, catalogs: list[dict]) -> tuple[str, str | None]:
    key = grant["auth_key"]
    addons, last_modified = await stremio.addon_collection_get(key)
    matches = [i for i, addon in enumerate(addons) if _matches(addon, user)]
    if len(matches) != 1:
        return ("missing" if not matches else "ambiguous"), None
    index = matches[0]
    addon = addons[index]
    digest = _digest(catalogs)
    installed = addon["manifest"].get("catalogs")
    if isinstance(installed, list) and _digest(installed) == digest:
        return "unchanged", None

    latest, latest_modified = await stremio.addon_collection_get(key)
    if latest_modified != last_modified or _digest(latest) != _digest(addons):
        return "collection_changed", None
    if not grants("stremio").find_one({
        **selector(grant), "push_enabled": {"$ne": False}, "expired": {"$ne": True},
    }, {"_id": 1}):
        return "superseded", None

    latest[index] = {**addon, "manifest": {**addon["manifest"], "catalogs": catalogs}}
    await stremio.addon_collection_set(key, latest)
    return "pushed", digest


async def run_push(uid: str) -> None:
    key = f"stremio-push:{uid}"
    owner = None
    try:
        owner = claim_write_lease(key, duration=35)
        if not owner:
            return
        await _run_claimed(uid)
    except Exception as error:
        logger.warning("Stremio catalog push failed: %s", type(error).__name__)
    finally:
        if owner:
            try:
                release_write_lease(key, owner)
            except Exception as error:
                logger.warning("Stremio push lease release failed: %s", type(error).__name__)


async def _run_claimed(uid: str) -> None:
    collection = grants("stremio")
    now = datetime.now(UTC)
    grant = collection.find_one({
        "_id": uid, "push_due_at": {"$lte": now},
        "push_enabled": {"$ne": False}, "expired": {"$ne": True},
    })
    if not grant:
        return
    scope = selector(grant)
    requested = {**scope, "push_request": grant["push_request"]}
    # The hourly limit counts writes only: a skipped attempt (not installed yet, unchanged) costs nothing.
    last = grant.get("pushed_at")
    if last and last.replace(tzinfo=UTC) + INTERVAL > now:
        collection.update_one(requested, {"$set": {"push_due_at": last.replace(tzinfo=UTC) + INTERVAL}})
        return
    if not collection.update_one(requested, {"$set": {"push_attempted_at": now}}).matched_count:
        return
    user = exact_user(uid)
    digest = None
    outcome = "no_permission"
    if user and not user.get("is_guest") and grant.get("can_manage_addons"):
        try:
            async with asyncio.timeout(24):
                outcome, digest = await _push(grant, user, filter_user_catalogs(user))
        except stremio.InvalidKey:
            logger.warning("Stremio rejected the catalog push credential")
            expire("stremio", grant)
            outcome = "expired"
        except Exception as error:
            logger.warning("Stremio catalog push failed: %s", type(error).__name__)
            outcome = "failed"
    fields = {"push_outcome": outcome}
    if digest is not None:
        fields.update(push_digest=digest, pushed_at=datetime.now(UTC))
    collection.update_one(scope, {"$set": fields})
    # A request that arrived during the write has its own due time.
    if outcome == "collection_changed":
        collection.update_one(requested, {"$set": {"push_due_at": now + INTERVAL}})
    else:
        collection.update_one(requested, {"$unset": {"push_due_at": "", "push_request": ""}})


def request_push(uid: str) -> None:
    try:
        result = grants("stremio").update_one(
            {"_id": uid, "push_enabled": {"$ne": False}, "expired": {"$ne": True}},
            {"$set": {"push_due_at": datetime.now(UTC), "push_request": token_hex(12)}},
        )
        if result.matched_count:
            task = asyncio.create_task(run_push(uid))
            _tasks.add(task)
            task.add_done_callback(_tasks.discard)
    except Exception as error:
        logger.warning("Stremio catalog push could not be scheduled: %s", type(error).__name__)


def set_push_enabled(uid: str, enabled: bool, link_id: str) -> bool:
    update = {"$set": {"push_enabled": enabled}}
    if not enabled:
        update["$unset"] = {"push_due_at": "", "push_request": ""}
    return bool(grants("stremio").update_one({"_id": uid, "link_id": link_id}, update).matched_count)


async def sweep_pushes() -> None:
    while True:
        await asyncio.sleep(30)
        try:
            due = grants("stremio").find({
                "push_due_at": {"$lte": datetime.now(UTC)},
                "push_enabled": {"$ne": False}, "expired": {"$ne": True},
            }, {"_id": 1}).sort("push_due_at", 1).limit(40)
            await asyncio.gather(*(run_push(row["_id"]) for row in due))
        except Exception as error:
            logger.warning("Stremio push sweep failed: %s", type(error).__name__)


async def stop_pushes() -> None:
    tasks = tuple(_tasks)
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
