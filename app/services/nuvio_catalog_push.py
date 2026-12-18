"""Refresh an existing Nuvio installation when its generated headings change."""
import asyncio
from datetime import UTC, datetime
from hashlib import sha256
from json import dumps
from secrets import token_hex

from app.api import nuvio
from app.lib.addon_url import manifest_url, owns_manifest_url
from app.lib.log import get_logger
from app.routes.manifest.catalogs import filter_user_catalogs, recommendation_names
from app.services import nuvio_user_auth
from app.services.db.playback_grants import LinkConflict, account_lock, exact_user, grants, identity_digest, selector
from app.services.db.write_leases import claim_write_lease, release_write_lease

logger = get_logger("recs")


def _digest(user, previous_slots=None):
    catalogs = filter_user_catalogs(user, previous_slots=previous_slots)
    return sha256(dumps(recommendation_names(catalogs), sort_keys=True).encode()).hexdigest()


def remember_names(grant, user):
    try:
        grants("nuvio").update_one(selector(grant), {"$set": {"push_names": _digest(user)}})
    except Exception as error:
        logger.warning("Could not record Nuvio headings: %s", type(error).__name__)


def seed_names(user, previous_slots):
    # Older installations only have a URL. Snapshot the visible names before
    # publication without rotating or assigning any slots in the old cache.
    try:
        query = {"_id": str(user["uid"]), "expired": {"$ne": True}, "push_names": {"$exists": False}}
        collection = grants("nuvio")
        grant = collection.find_one(query, {"link_id": 1})
        if grant:
            collection.update_one({**query, **selector(grant)}, {"$set": {"push_names": _digest(user, previous_slots)}})
    except Exception as error:
        logger.warning("Could not snapshot Nuvio headings: %s", type(error).__name__)


async def reinstall(token: str, account_id: str, index: int, user: dict, previous: dict) -> str:
    destination = manifest_url(user)
    position = previous["sort_order"]

    async def read():
        rows = await nuvio.addon_rows(token, account_id, index)
        return [row for row in rows if owns_manifest_url(row.get("url"), user)]

    def confirmed(rows):
        return (len(rows) == 1 and rows[0]["id"] != previous["id"]
                and rows[0]["url"] == destination and rows[0]["sort_order"] == position
                and rows[0].get("enabled", True))

    try:
        await nuvio.remove_addon(token, account_id, index, previous)
        await nuvio.insert_addon(token, account_id, index, destination, position)
        if confirmed(await read()):
            return "reinstalled"
        raise nuvio.NuvioError()
    except (Exception, asyncio.CancelledError) as error:
        # A response can be lost after a successful write. Never insert twice.
        try:
            async with asyncio.timeout(10):
                current = await read()
                if confirmed(current):
                    outcome = "reinstalled"
                elif current:
                    outcome = "reinstall_failed"
                else:
                    await nuvio.insert_addon(
                        token, account_id, index, previous["url"], position,
                        name=previous.get("name") or "AniSync", enabled=previous.get("enabled", True),
                    )
                    restored = await read()
                    outcome = "restored" if any(r["url"] == previous["url"] for r in restored) else "recovery_failed"
        except Exception as recovery_error:
            logger.warning("Nuvio reinstall recovery failed: %s", type(recovery_error).__name__)
            outcome = "recovery_failed"
        if isinstance(error, (asyncio.CancelledError, nuvio.InvalidSession)):
            raise
        return outcome


async def _refresh(token, grant, request):
    account = grant["account_id"]
    profile = nuvio_user_auth.linked_profile(await nuvio.profiles(token, account), grant)
    if profile.uses_primary_addons and profile.index != 1:
        return "shared_profile"
    key = f"nuvio-install:{identity_digest(grant['issuer'], account, profile.index)}"
    owner = claim_write_lease(key, duration=35)
    if not owner:
        raise LinkConflict()
    try:
        async with asyncio.timeout(23):
            rows = await nuvio.addon_rows(token, account, profile.index)
            with account_lock(grant["_id"]):
                current = grants("nuvio").find_one(request, {"push_names": 1})
                user = exact_user(grant["_id"])
                if not current or not user or user.get("is_guest") or not user.get("enable_recommendations"):
                    return "superseded"
                digest = _digest(user)
                if current.get("push_names") == digest:
                    return "unchanged"
                matches = [r for r in rows if owns_manifest_url(r.get("url"), user)]
                if len(matches) != 1:
                    return "ambiguous" if matches else "missing"
                row = matches[0]
                if row.get("enabled") is not True or not row.get("id") or type(row.get("sort_order")) is not int:
                    return "inactive"
                result = await reinstall(token, account, profile.index, user, row)
                if result == "reinstalled":
                    grants("nuvio").update_one(selector(grant), {"$set": {"push_names": digest}})
                return result
    finally:
        release_write_lease(key, owner)


async def run_push(uid):
    try:
        collection = grants("nuvio")
        grant = collection.find_one({"_id": uid, "push_due_at": {"$lte": datetime.now(UTC)}, "expired": {"$ne": True}})
        if not grant:
            return
        request = {**selector(grant), "push_request": grant["push_request"], "expired": {"$ne": True}}
        user = exact_user(uid)
        if not user or user.get("is_guest") or not user.get("enable_recommendations"):
            outcome = "superseded"
        elif grant.get("push_names") == _digest(user):
            outcome = "unchanged"
        else:
            try:
                outcome = await nuvio_user_auth.with_access(grant, lambda token: _refresh(token, grant, request))
            except LinkConflict:
                return  # Busy manual install. The sweep retries after the lease is released.
            except Exception as error:
                logger.warning("Nuvio catalog refresh failed: %s", type(error).__name__)
                outcome = "failed"
        collection.update_one(request, {"$set": {"push_outcome": outcome}, "$unset": {"push_due_at": "", "push_request": ""}})
    except Exception as error:
        logger.warning("Nuvio catalog job failed: %s", type(error).__name__)


def schedule(uid):
    try:
        return grants("nuvio").update_one(
            {"_id": uid, "expired": {"$ne": True}, "push_names": {"$exists": True}},
            {"$set": {"push_due_at": datetime.now(UTC), "push_request": token_hex(12)}},
        ).matched_count
    except Exception as error:
        logger.warning("Could not schedule Nuvio catalog refresh: %s", type(error).__name__)
        return False
