import asyncio
from datetime import UTC, datetime, timedelta
from secrets import token_urlsafe

from quart import session

from app.api import stremio
from app.lib.log import get_logger
from app.services.db.playback_grants import account_lock, bind, db, grants, identity_digest, private_hint, unlink
from app.services.db.write_leases import claim_write_lease, release_write_lease
from app.services.stremio_catalog_push import request_push, set_push_enabled

from .blueprint import auth_bp
from .playback import (
    PROOF,
    after_disconnect,
    connect_error,
    connection_target,
    field,
    finish_signin,
    limit_attempt,
    payload,
    refresh_recommendations,
    response,
    target_uid,
)

logger = get_logger("auth")
PROVIDER = "stremio"


def _public_profile(profile: stremio.Profile) -> dict:
    return {"id": profile.id, "name": profile.name, "has_pin": profile.has_pin}


def _connect(
    key: str, user: dict, profile: stremio.Profile, local_key: bool, target: str | None, signin_uid: str | None,
):
    account_id, profile_id = stremio.account_identity(user)
    if profile.primary and profile_id or not profile.primary and profile.id != profile_id:
        raise stremio.StremioError()
    identity = identity_digest(account_id, profile_id or "primary")
    uid, created, enabled = bind(PROVIDER, identity, {
        "auth_key": key, "account_id": account_id, "profile_id": profile_id, "profile_name": profile.name,
        "email_hint": private_hint(user.get("email")), "can_manage_addons": profile.can_manage_addons,
        "local_key": local_key,
    }, target, session.get(PROOF), expected_signin_uid=signin_uid)
    finish_signin(PROVIDER, identity, uid, created, enabled)
    request_push(uid)
    refresh_recommendations(uid)
    return response(ok=True, login_enabled=enabled)


@auth_bp.post("/connect-stremio")
async def connect_stremio():
    try:
        data = await payload()
        target, signin_uid = connection_target(data)
        key = field(data, "auth_key", 4096, required=False).strip()
        email = field(data, "email", 320, required=not key).strip()
        password = field(data, "password", 4096, required=not key)
        if key and (email or password):
            raise ValueError()
        bucket = f"key:{key}" if key else f"email:{email.casefold()}"
        if not limit_attempt(PROVIDER, bucket):
            return response(429)
        local_key = not key
        if local_key:
            key = await stremio.login(email, password)
        del data, password, bucket
        user = await stremio.get_user(key)
        profiles = stremio.profiles(user)
        if len(profiles) == 1:
            return _connect(key, user, profiles[0], local_key, target, signin_uid)
        # The nonce is per browser session, including first requests with no previous cookie.
        binding = session.get("stremio_attempt_binding") or token_urlsafe(24)
        session["stremio_attempt_binding"] = binding
        attempt = token_urlsafe(24)
        collection = db.get_collection("stremio_signin_attempts")
        collection.delete_many({"binding": binding})
        collection.insert_one({
            "_id": identity_digest(attempt), "binding": binding, "target_uid": target, "signin_uid": signin_uid,
            "auth_key": key, "local_key": local_key, "account_id": stremio.account_identity(user)[0],
            "email_hint": private_hint(user.get("email")),
            "profiles": [_public_profile(profile) | {
                "primary": profile.primary, "can_manage_addons": profile.can_manage_addons,
            } for profile in profiles],
            "expires_at": datetime.now(UTC) + timedelta(minutes=5),
        })
        return response(202, ok=True, attempt=attempt, profiles=[_public_profile(p) for p in profiles])
    except Exception as error:
        return connect_error(error)


@auth_bp.post("/connect-stremio/profile")
async def select_stremio_profile():
    try:
        data = await payload()
        target, signin_uid = connection_target(data)
        attempt = field(data, "attempt", 100)
        profile_id = field(data, "profile_id", 128)
        pin = field(data, "pin", 128, required=False)
        binding = session.get("stremio_attempt_binding")
        if not binding:
            return response(403)
        if not limit_attempt(PROVIDER, f"attempt:{attempt}"):
            return response(429)
        collection = db.get_collection("stremio_signin_attempts")
        where = {
            "_id": identity_digest(attempt), "binding": binding, "target_uid": target, "signin_uid": signin_uid,
            "expires_at": {"$gt": datetime.now(UTC)},
        }
        lease_key = f"stremio-profile:{where['_id']}"
        owner = claim_write_lease(lease_key, duration=30)
        if not owner:
            return response(409)
        try:
            pending = collection.find_one(where)
            choice = next((item for item in (pending or {}).get("profiles", []) if item["id"] == profile_id), None)
            if not choice or (choice["has_pin"] and not pin):
                return response(400)
            profile = stremio.Profile(**choice)
            key = pending["auth_key"]
            async with asyncio.timeout(22):
                if not profile.primary or profile.has_pin:
                    key = await stremio.authenticate_profile(key, profile_id, pin)
                user = await stremio.get_user(key)
            if stremio.account_identity(user)[0] != pending["account_id"]:
                return response(400)
            if not collection.find_one_and_delete(where):
                return response(409)
            session.pop("stremio_attempt_binding", None)
            return _connect(key, user, profile, pending["local_key"], target, signin_uid)
        finally:
            try:
                release_write_lease(lease_key, owner)
            except Exception as error:
                logger.warning("Stremio profile lease release failed: %s", type(error).__name__)
    except Exception as error:
        return connect_error(error)


@auth_bp.post("/disconnect-stremio")
async def disconnect_stremio():
    try:
        await payload()
        uid = target_uid()
        if not uid:
            return response(403)
        grant = unlink(PROVIDER, uid, session.get(PROOF))
        if grant:
            refresh_recommendations(uid)
        # Pasted keys may still be in use by the user's client.
        if grant and grant.get("local_key"):
            try:
                with account_lock(uid):
                    if not grants(PROVIDER).find_one({"identity": grant["identity"]}, {"_id": 1}):
                        async with asyncio.timeout(5):
                            await stremio.logout(grant["auth_key"])
            except Exception as error:
                logger.warning("Stremio logout failed: %s", type(error).__name__)
        return response(ok=True, signed_in=after_disconnect(uid))
    except Exception as error:
        return connect_error(error)


@auth_bp.post("/stremio/push-preference")
async def stremio_push_preference():
    try:
        data = await payload()
        uid = target_uid()
        enabled = data.get("enabled")
        if not uid or type(enabled) is not bool:
            return response(400)
        with account_lock(uid):
            if target_uid() != uid:
                return response(403)
            grant = grants(PROVIDER).find_one({"_id": uid}, {"link_id": 1})
            if not grant or not set_push_enabled(uid, enabled, grant["link_id"]):
                return response(409)
        if enabled:
            request_push(uid)
        return response(ok=True)
    except Exception as error:
        return connect_error(error)
