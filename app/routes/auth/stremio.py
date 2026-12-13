import asyncio
from datetime import UTC, datetime, timedelta
from secrets import token_urlsafe

from quart import session

from app.api import stremio
from app.lib.log import get_logger
from app.services.db.playback_grants import LinkConflict, account_lock, bind, db, exact_user, grants, identity_digest, private_hint, unlink
from app.services.db.install_links import mark_install_delivered
from app.services.db.write_leases import claim_write_lease, release_write_lease
from app.services.stremio_catalog_push import install_to_collection, request_push, set_push_enabled

from .blueprint import auth_bp
from .playback import (
    FAILURE,
    PROOF,
    after_disconnect,
    connect_error,
    connection_target,
    field,
    finish_signin,
    limit_attempt,
    maybe_playback_claim,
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
    email: str | None = None, enc_password: str | None = None, profile_pin: str | None = None,
):
    account_id, profile_id = stremio.account_identity(user)
    if profile.primary and profile_id or not profile.primary and profile.id != profile_id:
        raise stremio.StremioError()
    identity = identity_digest(account_id, profile_id or "primary")
    fields = {
        "auth_key": key, "account_id": account_id, "profile_id": profile_id, "profile_name": profile.name,
        "email_hint": private_hint(user.get("email")), "can_manage_addons": profile.can_manage_addons,
        "local_key": local_key,
    }
    if email and enc_password:
        fields["email"] = email
        fields["encrypted_password"] = enc_password
    if profile_pin:
        from app.services.crypto import encrypt_credential
        fields["encrypted_profile_pin"] = encrypt_credential(profile_pin)
    try:
        uid, created, enabled = bind(PROVIDER, identity, fields, target, session.get(PROOF), expected_signin_uid=signin_uid)
    except LinkConflict:
        claim_url = maybe_playback_claim(PROVIDER, identity, fields, target, signin_uid)
        if claim_url:
            return {"ok": False, "error": FAILURE, "claim_url": claim_url}, 409, {"Cache-Control": "no-store"}
        raise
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
        enc_password = None
        if local_key:
            from app.services.crypto import encrypt_credential
            key = await stremio.login(email, password)
            enc_password = encrypt_credential(password)
        del data, password, bucket
        user = await stremio.get_user(key)
        profiles = stremio.profiles(user)
        if len(profiles) == 1:
            return _connect(key, user, profiles[0], local_key, target, signin_uid, email=email if local_key else None, enc_password=enc_password)
        # The nonce is per browser session, including first requests with no previous cookie.
        binding = session.get("stremio_attempt_binding") or token_urlsafe(24)
        session["stremio_attempt_binding"] = binding
        attempt = token_urlsafe(24)
        collection = db.get_collection("stremio_signin_attempts")
        collection.delete_many({"binding": binding})
        attempt_doc = {
            "_id": identity_digest(attempt), "binding": binding, "target_uid": target, "signin_uid": signin_uid,
            "auth_key": key, "local_key": local_key, "account_id": stremio.account_identity(user)[0],
            "email_hint": private_hint(user.get("email")),
            "profiles": [_public_profile(profile) | {
                "primary": profile.primary, "can_manage_addons": profile.can_manage_addons,
            } for profile in profiles],
            "expires_at": datetime.now(UTC) + timedelta(minutes=5),
        }
        if local_key and email and enc_password:
            attempt_doc["email"] = email
            attempt_doc["encrypted_password"] = enc_password
        collection.insert_one(attempt_doc)
        return response(202, ok=True, attempt=attempt, profiles=[_public_profile(p) for p in profiles])
    except Exception as error:
        return connect_error(error)


def _profile_attempt_filter(data: dict) -> dict:
    target, signin_uid = connection_target(data)
    attempt = field(data, "attempt", 100)
    binding = session.get("stremio_attempt_binding")
    if not binding:
        raise PermissionError()
    return {
        "_id": identity_digest(attempt), "binding": binding, "target_uid": target, "signin_uid": signin_uid,
        "expires_at": {"$gt": datetime.now(UTC)},
    }


@auth_bp.post("/connect-stremio/profiles")
async def resume_stremio_profiles():
    try:
        where = _profile_attempt_filter(await payload())
        pending = db.get_collection("stremio_signin_attempts").find_one(where, {"profiles": 1})
        if not pending:
            return response(404)
        return response(ok=True, profiles=[
            {"id": row["id"], "name": row["name"], "has_pin": row["has_pin"]}
            for row in pending["profiles"]
        ])
    except Exception as error:
        return connect_error(error)


@auth_bp.post("/connect-stremio/profile")
async def select_stremio_profile():
    try:
        data = await payload()
        where = _profile_attempt_filter(data)
        profile_id = field(data, "profile_id", 128)
        pin = field(data, "pin", 128, required=False)
        if not limit_attempt(PROVIDER, f"attempt:{data['attempt']}"):
            return response(429)
        collection = db.get_collection("stremio_signin_attempts")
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
            email = pending.get("email")
            enc_password = pending.get("encrypted_password")
            res = _connect(
                key, user, profile, pending["local_key"], where["target_uid"], where["signin_uid"],
                email=email, enc_password=enc_password, profile_pin=pin if pin else None,
            )
            if isinstance(res, tuple) and len(res) >= 2 and res[1] >= 400:
                return res
            collection.find_one_and_delete(where)
            session.pop("stremio_attempt_binding", None)
            return res
        finally:
            try:
                release_write_lease(lease_key, owner)
            except Exception as error:
                logger.warning("Stremio profile lease release failed: %s", type(error).__name__)
    except Exception as error:
        return connect_error(error)


WEB_START = "stremio_web_signin"
WEB_START_TTL = 600


@auth_bp.post("/stremio-web-start")
async def stremio_web_start():
    """Mark this browser as starting a Stremio web sign-in; the callback only accepts keys after this."""
    try:
        data = await payload()
        target, signin_uid = connection_target(data)
        session[WEB_START] = {
            "nonce": token_urlsafe(16), "at": datetime.now(UTC).timestamp(),
            "target": target, "signin_uid": signin_uid,
        }
        return response(ok=True)
    except Exception as error:
        return connect_error(error)


@auth_bp.get("/stremio-callback")
async def stremio_callback():
    from quart import flash, redirect, request, url_for
    key = (request.args.get("authKey") or request.args.get("key") or "").strip()
    started = session.pop(WEB_START, None)
    if not key:
        await flash("Stremio authentication was cancelled or returned no key.", "warning")
        return redirect(url_for("ui.configure") if session.get("user") else "/")
    if (
        not isinstance(started, dict) or not isinstance(started.get("at"), (int, float))
        or not 0 <= datetime.now(UTC).timestamp() - started["at"] <= WEB_START_TTL
    ):
        # A callback this browser didn't start (or a stale one) must not bind a key to the session's account.
        await flash("Stremio sign-in expired. Start it again from AniSync.", "warning")
        return redirect(url_for("ui.configure") if session.get("user") else "/")

    try:
        target, signin_uid = started.get("target"), started.get("signin_uid")
        if target and target != target_uid():
            raise PermissionError()
        user = await stremio.get_user(key)
        profiles = stremio.profiles(user)
        if len(profiles) == 1:
            res = _connect(key, user, profiles[0], local_key=False, target=target, signin_uid=signin_uid)
            if isinstance(res, tuple) and len(res) >= 2 and res[1] == 409 and isinstance(res[0], dict) and res[0].get("claim_url"):
                return redirect(res[0]["claim_url"], code=303)
            await flash(f"Connected to Stremio ({profiles[0].name})", "success")
            return redirect(url_for("ui.configure") if session.get("user") else "/")

        binding = session.get("stremio_attempt_binding") or token_urlsafe(24)
        session["stremio_attempt_binding"] = binding
        attempt = token_urlsafe(24)
        collection = db.get_collection("stremio_signin_attempts")
        collection.delete_many({"binding": binding})
        collection.insert_one({
            "_id": identity_digest(attempt), "binding": binding, "target_uid": target, "signin_uid": signin_uid,
            "auth_key": key, "local_key": False, "account_id": stremio.account_identity(user)[0],
            "email_hint": private_hint(user.get("email")),
            "profiles": [_public_profile(p) | {
                "primary": p.primary, "can_manage_addons": p.can_manage_addons,
            } for p in profiles],
            "expires_at": datetime.now(UTC) + timedelta(minutes=5),
        })
        dest = url_for("ui.configure") if session.get("user") else "/"
        return redirect(f"{dest}?stremio_attempt={attempt}")
    except Exception as error:
        logger.warning("Stremio callback failed: %s", type(error).__name__)
        await flash("Failed to connect Stremio account.", "danger")
        return redirect(url_for("ui.configure") if session.get("user") else "/")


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


@auth_bp.post("/stremio/install")
async def install_stremio():
    try:
        await payload()
        uid = target_uid()
        if not uid:
            return response(403)
        if not limit_attempt("stremio-install"):
            return response(429)
        user = exact_user(uid)
        grant = grants(PROVIDER).find_one({"_id": uid})
        if not user or not grant or grant.get("expired"):
            return response(409)
        if not grant.get("can_manage_addons"):
            return response(ok=False, result="no_permission", profile=grant.get("profile_name") or "Stremio")
        outcome = await install_to_collection(uid, user, grant)
        if outcome in ("installed", "updated", "already_installed"):
            mark_install_delivered(uid, PROVIDER)
        return response(
            ok=outcome in ("installed", "updated", "already_installed"),
            result=outcome,
            profile=grant.get("profile_name") or "Stremio",
        )
    except Exception as error:
        return connect_error(error)
