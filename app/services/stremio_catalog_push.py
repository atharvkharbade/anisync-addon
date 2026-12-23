"""Coalesce Stremio collection writes across AniSync workers."""
import asyncio
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from json import dumps
from secrets import token_hex

from app.api import stremio
from app.lib.addon_url import addon_url_key, manifest_url, owns_manifest_url
from app.lib.log import get_logger
from app.routes.manifest.builder import MANIFEST, build_user_manifest, filter_user_catalogs
from app.routes.manifest.catalogs import SHOW_PAGE_CATALOG_IDS, recommendation_names
from app.services import nuvio_catalog_push
from app.services.db.connection import users_collection
from app.services.db.install_links import (
    GENERATION,
    LEGACY_STREMIO,
    STREMIO_ELIGIBLE,
    STREMIO_REPLACEMENT,
    install_key_digest,
    legacy_migration_candidates,
    prepare_legacy_migration,
)
from app.services.db.playback_grants import LinkConflict, account_lock, exact_user, expire, grants, selector
from app.services.db.users import legacy_uid_allowed, observed_user_fields, user_document_selector
from app.services.db.write_leases import claim_write_lease, release_write_lease
from app.services.stremio_credentials import stremio_key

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
        and owns_manifest_url(addon.get("transportUrl"), user, stremio_scheme=True, include_legacy_uid=True)
    )


def _resource_name(entry) -> str | None:
    if isinstance(entry, str):
        return entry
    if isinstance(entry, dict):
        return entry.get("name")
    return None


def _ensure_show_page_resources(manifest: dict, catalogs: list[dict]) -> list | None:
    if not any(isinstance(c, dict) and c.get("id") in SHOW_PAGE_CATALOG_IDS for c in catalogs):
        return None
    installed = manifest.get("resources")
    if installed is None:
        return ["subtitles", "catalog", "meta"]
    if not isinstance(installed, list):
        return ["subtitles", "catalog", "meta"]
    names = {_resource_name(item) for item in installed}
    missing = [name for name in ("catalog", "meta") if name not in names]
    if not missing:
        return None
    updated = list(installed)
    insert_at = 1 if updated and _resource_name(updated[0]) == "subtitles" else 0
    for offset, name in enumerate(missing):
        updated.insert(insert_at + offset, name)
    return updated


async def _push(grant: dict, user: dict, catalogs: list[dict]) -> tuple[str, str | None]:
    key = stremio_key(grant)
    addons, last_modified = await stremio.addon_collection_get(key)
    matches = [i for i, addon in enumerate(addons) if _matches(addon, user)]
    if len(matches) != 1:
        return ("missing" if not matches else "ambiguous"), None
    index = matches[0]
    addon = addons[index]
    digest = _digest(catalogs)
    installed = addon["manifest"].get("catalogs")
    updated_resources = _ensure_show_page_resources(addon["manifest"], catalogs)
    if isinstance(installed, list) and _digest(installed) == digest and updated_resources is None:
        return "unchanged", None

    # A rebuild can finish seconds after a manual install. Only a change to
    # generated headings should bypass the ordinary one-hour write limit.
    reinstall = (
        grant.get("push_recommendations") and user.get("enable_recommendations")
        and isinstance(installed, list) and recommendation_names(installed) != recommendation_names(catalogs)
    )
    if reinstall:
        if not owns_manifest_url(addon.get("transportUrl"), user, stremio_scheme=True):
            return "superseded", None
        if (addon.get("flags") or {}).get("protected") or addon.get("enabled") is False:
            return "protected", None
    elif _cooldown_until(grant, datetime.now(UTC)):
        return "deferred", None

    latest, latest_modified = await stremio.addon_collection_get(key)
    if latest_modified != last_modified or _digest(latest) != _digest(addons):
        return "collection_changed", None
    active = {**selector(grant), "push_enabled": {"$ne": False}, "expired": {"$ne": True}}
    if reinstall:
        active.update(can_manage_addons=True, push_request=grant["push_request"])
    if not grants("stremio").find_one(active, {"_id": 1}):
        return "superseded", None

    if reinstall:
        current = exact_user(grant["_id"])
        if not current or current.get("is_guest") or not current.get("enable_recommendations") or manifest_url(current) != manifest_url(user):
            return "superseded", None
        desired = build_user_manifest(grant["_id"], current, schedule_recommendations=False)
        if recommendation_names(desired["catalogs"]) != recommendation_names(catalogs):
            return "collection_changed", None
        outcome = await _reinstall(key, current, latest, matches, desired)
        return outcome, _digest(desired["catalogs"]) if outcome == "reinstalled" else None

    new_manifest = {**addon["manifest"], "catalogs": catalogs}
    if updated_resources is not None:
        new_manifest["resources"] = updated_resources
    latest[index] = {**addon, "manifest": new_manifest}
    await stremio.addon_collection_set(key, latest)
    return "pushed", digest


def _replacement_scope(user: dict, job: dict, field: str) -> dict:
    return {
        **user_document_selector(user), **observed_user_fields(user, (GENERATION, "manifest_token")),
        f"{field}.job_id": job["job_id"], f"{field}.status": "pending",
    }


async def _replace_install(grant: dict, user: dict, job: dict, field: str = STREMIO_REPLACEMENT) -> str:
    auth_key = stremio_key(grant)
    addons, last_modified = await stremio.addon_collection_get(auth_key)
    destination = manifest_url(user)
    old_indices = []
    current_indices = []
    for index, addon in enumerate(addons):
        manifest = addon.get("manifest")
        if not isinstance(manifest, dict) or manifest.get("id") != MANIFEST["id"]:
            continue
        url = addon.get("transportUrl")
        install_key = addon_url_key(url, stremio_scheme=True)
        if install_key and install_key == user.get("manifest_token"):
            current_indices.append(index)
        elif install_key and install_key_digest(install_key) in job["predecessors"]:
            old_indices.append(index)
    if len(current_indices) == 1 and not old_indices:
        return "updated"
    if current_indices or len(old_indices) != 1:
        return "needs_reinstall"

    latest, latest_modified = await stremio.addon_collection_get(auth_key)
    if latest_modified != last_modified or _digest(latest) != _digest(addons):
        return "retry"
    index = old_indices[0]
    uid = str(user["uid"])
    with account_lock(uid):
        current = users_collection.find_one(_replacement_scope(user, job, field))
        if not current:
            return "superseded"
        if not grants("stremio").find_one({**selector(grant), **STREMIO_ELIGIBLE}, {"_id": 1}):
            return "needs_reinstall"
        latest[index] = {
            **latest[index], "transportUrl": destination,
            "manifest": build_user_manifest(uid, current, schedule_recommendations=False),
        }
        await stremio.addon_collection_set(auth_key, latest)
    return "updated"


async def _run_replacement(user: dict, now: datetime, field: str = STREMIO_REPLACEMENT) -> bool:
    parent, _, provider = field.rpartition(".")
    job = user.get(parent, {}).get(provider) or {}
    due_at = job.get("due_at")
    if job.get("status") != "pending" or not due_at or due_at.replace(tzinfo=UTC) > now:
        return False
    uid = str(user["uid"])
    grant = grants("stremio").find_one({"_id": uid, "link_id": job["link_id"], **STREMIO_ELIGIBLE})
    outcome = "needs_reinstall"
    if grant:
        try:
            async with asyncio.timeout(24):
                outcome = await _replace_install(grant, user, job, field)
        except stremio.InvalidKey:
            from app.services.stremio_renewal import RenewalUnavailable, renew_stremio_session
            try:
                new_key = await renew_stremio_session(grant)
            except RenewalUnavailable:
                outcome = "retry"
                new_key = None
            else:
                if new_key:
                    try:
                        async with asyncio.timeout(24):
                            outcome = await _replace_install(grant, user, job, field)
                    except stremio.InvalidKey:
                        expire("stremio", grant)
                    except Exception as error:
                        # Only a rejected key ends the grant; anything else is retried.
                        logger.warning("Stremio install-link replacement failed after renewal: %s", type(error).__name__)
                        outcome = "retry"
                else:
                    expire("stremio", grant)
        except LinkConflict:
            outcome = "retry"
        except Exception as error:
            logger.warning("Stremio install-link replacement failed: %s", type(error).__name__)
            outcome = "retry"
    if outcome == "superseded":
        return True
    attempts = job["attempts"] + 1
    if outcome == "retry" and attempts < 3:
        updated = {**job, "attempts": attempts, "due_at": now + timedelta(seconds=30)}
    else:
        updated = {
            "status": "failed" if outcome == "retry" else outcome, "link_id": job["link_id"],
            "predecessors": job["predecessors"],
        }
    users_collection.update_one(_replacement_scope(user, job, field), {"$set": {field: updated}})
    return True


async def run_push(uid: str) -> None:
    key = f"stremio-push:{uid}"
    owner = None
    try:
        owner = claim_write_lease(key, duration=35)
        if not owner:
            return
        user = exact_user(uid)
        now = datetime.now(UTC)
        if user:
            if await _run_replacement(user, now) or await _run_replacement(user, now, LEGACY_STREMIO):
                return
            if not user.get("is_guest") and legacy_uid_allowed(user):
                prepared = prepare_legacy_migration(uid, now)
                if prepared:
                    await _run_replacement(prepared, now, LEGACY_STREMIO)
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


def _cooldown_until(grant, now):
    last = grant.get("pushed_at")
    due = last.replace(tzinfo=UTC) + INTERVAL if last else None
    return due if due and due > now else None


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
    due = _cooldown_until(grant, now)
    if due and not grant.get("push_recommendations"):
        collection.update_one(requested, {"$set": {"push_due_at": due}})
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
            from app.services.stremio_renewal import RenewalUnavailable, renew_stremio_session
            try:
                new_key = await renew_stremio_session(grant)
            except RenewalUnavailable as error:
                logger.warning("Stremio catalog push renewal unavailable: %s", type(error).__name__)
                outcome = "failed"
            else:
                if new_key:
                    try:
                        async with asyncio.timeout(24):
                            outcome, digest = await _push(grant, user, filter_user_catalogs(user))
                    except stremio.InvalidKey:
                        logger.warning("Stremio rejected catalog push after renewal")
                        expire("stremio", grant)
                        outcome = "expired"
                    except Exception as error:
                        logger.warning("Stremio catalog push failed after renewal: %s", type(error).__name__)
                        outcome = "failed"
                else:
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
    if outcome == "deferred":
        collection.update_one(requested, {"$set": {"push_due_at": due}, "$unset": {"push_recommendations": ""}})
    elif outcome == "collection_changed":
        collection.update_one(requested, {"$set": {"push_due_at": now + INTERVAL}})
    else:
        collection.update_one(requested, {"$unset": {"push_due_at": "", "push_request": "", "push_recommendations": ""}})


async def _reinstall(key: str, user: dict, addons: list[dict], matches: list[int], desired: dict) -> str:
    # Shared by explicit installs and changed recommendation headings.
    position = matches[0]
    original = addons[position]
    fresh = {**original, "transportUrl": manifest_url(user), "manifest": desired}
    remaining = [addon for i, addon in enumerate(addons) if i not in matches]

    async def read():
        current, _ = await stremio.addon_collection_get(key)
        return current, [row for row in current if _matches(row, user)]

    def confirmed(rows):
        return (len(rows) == 1 and rows[0].get("transportUrl") == fresh["transportUrl"]
                and rows[0].get("manifest", {}).get("catalogs") == desired["catalogs"]
                and rows[0].get("manifest", {}).get("resources") == desired["resources"])

    removed = False
    try:
        await stremio.addon_collection_set(key, remaining)
        current, mine = await read()
        if mine:
            return "reinstall_failed"
        removed = True
        current.insert(position, fresh)
        await stremio.addon_collection_set(key, current)
        _, mine = await read()
        if confirmed(mine):
            return "reinstalled"
        raise stremio.StremioError()
    except (Exception, asyncio.CancelledError) as error:
        # A timed-out write may already have landed. Never replay a stale collection.
        try:
            async with asyncio.timeout(10):
                current, mine = await read()
                if removed and confirmed(mine):
                    outcome = "reinstalled"
                elif mine:
                    outcome = "reinstall_failed"
                else:
                    current.insert(position, original)
                    await stremio.addon_collection_set(key, current)
                    _, mine = await read()
                    outcome = "restored" if mine else "recovery_failed"
        except Exception as recovery_error:
            logger.warning("Stremio reinstall recovery failed: %s", type(recovery_error).__name__)
            outcome = "recovery_failed"
        if isinstance(error, (asyncio.CancelledError, stremio.InvalidKey)):
            raise
        return outcome


async def _install_once(key: str, grant: dict, uid: str, user: dict) -> str:
    addons, last_modified = await stremio.addon_collection_get(key)
    destination = manifest_url(user)
    desired = build_user_manifest(uid, user, schedule_recommendations=False)
    digest = _digest(desired["catalogs"])
    matches = [i for i, addon in enumerate(addons) if _matches(addon, user)]
    latest, latest_modified = await stremio.addon_collection_get(key)
    if latest_modified != last_modified or _digest(latest) != _digest(addons):
        raise LinkConflict()
    current_user = exact_user(uid)
    if not current_user or manifest_url(current_user) != destination or not grants("stremio").find_one(
        {**selector(grant), "expired": {"$ne": True}}, {"_id": 1}
    ):
        raise LinkConflict()

    if matches:
        outcome = await _reinstall(key, user, latest, matches, desired)
        if outcome != "reinstalled":
            return outcome
    else:
        # Just above the first addon that would take over AniSync's shows (else last), so the
        # app shows AniSync's seasons and episodes and the user's other rows keep their order.
        # Catalog only serves no shows, so it goes last and leaves the user's rows where they are.
        from app.services.addon_order import stremio_install_index
        position = len(latest) if user.get("catalog_only") else stremio_install_index(latest)
        latest.insert(position, {"transportUrl": destination, "manifest": desired})
        outcome = "installed"
        await stremio.addon_collection_set(key, latest)
    grants("stremio").update_one(
        selector(grant),
        {"$set": {"push_digest": digest, "pushed_at": datetime.now(UTC), "push_outcome": "pushed"}},
    )
    return outcome


async def install_to_collection(uid: str, user: dict, grant: dict) -> str:
    if user.get("is_guest") or not grant.get("can_manage_addons"):
        return "no_permission"
    lease_key = f"stremio-push:{uid}"
    owner = claim_write_lease(lease_key, duration=35)
    if not owner:
        raise LinkConflict()
    try:
        async with asyncio.timeout(22):
            try:
                return await _install_once(stremio_key(grant), grant, uid, user)
            except stremio.InvalidKey:
                from app.services.stremio_renewal import renew_stremio_session
                new_key = await renew_stremio_session(grant)
                if not new_key:
                    expire("stremio", grant)
                    return "expired"
                try:
                    return await _install_once(new_key, grant, uid, user)
                except stremio.InvalidKey:
                    expire("stremio", grant)
                    return "expired"
    finally:
        try:
            release_write_lease(lease_key, owner)
        except Exception as error:
            logger.warning("Stremio install lease release failed: %s", type(error).__name__)


def start_push(uid: str, *, nuvio: bool = False) -> None:
    task = asyncio.create_task(nuvio_catalog_push.run_push(uid) if nuvio else run_push(uid))
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


def request_push(uid: str, *, recommendations: bool = False) -> None:
    fields = {"push_due_at": datetime.now(UTC), "push_request": token_hex(12)}
    if recommendations:
        fields["push_recommendations"] = True
        if nuvio_catalog_push.schedule(uid):
            start_push(uid, nuvio=True)
    try:
        result = grants("stremio").update_one(
            {"_id": uid, "push_enabled": {"$ne": False}, "expired": {"$ne": True}},
            {"$set": fields},
        )
        if result.matched_count:
            start_push(uid)
    except Exception as error:
        logger.warning("Stremio catalog push could not be scheduled: %s", type(error).__name__)


async def sweep_pushes() -> None:
    while True:
        await asyncio.sleep(30)
        try:
            due = grants("stremio").find({
                "push_due_at": {"$lte": datetime.now(UTC)},
                "push_enabled": {"$ne": False}, "expired": {"$ne": True},
            }, {"_id": 1}).sort("push_due_at", 1).limit(40)
            uids = {row["_id"] for row in due}
            for field in (STREMIO_REPLACEMENT, LEGACY_STREMIO):
                due_field = f"{field}.due_at"
                replacements = users_collection.find({
                    due_field: {"$lte": datetime.now(UTC)},
                }, {"uid": 1}).sort(due_field, 1).limit(40)
                uids.update(row["uid"] for row in replacements)
            # Existing grants may never schedule another catalog push on their own.
            uids.update(legacy_migration_candidates())
            nuvio_due = grants("nuvio").find({
                "push_due_at": {"$lte": datetime.now(UTC)}, "expired": {"$ne": True},
            }, {"_id": 1}).sort("push_due_at", 1).limit(40)
            await asyncio.gather(*(run_push(uid) for uid in uids),
                                 *(nuvio_catalog_push.run_push(row["_id"]) for row in nuvio_due))
        except Exception as error:
            logger.warning("Stremio push sweep failed: %s", type(error).__name__)


async def stop_pushes() -> None:
    tasks = tuple(_tasks)
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
