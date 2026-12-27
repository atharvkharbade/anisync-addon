import asyncio
from datetime import UTC, datetime, timedelta
from secrets import token_hex, token_urlsafe

from quart import session

from app.services.crypto import encrypt_credential
from app.api import nuvio
from app.lib.addon_url import manifest_url, owns_manifest_url
from app.lib.log import get_logger
from app.services import nuvio_user_auth
from app.services.nuvio_catalog_push import reinstall as _reinstall, remember_names
from app.services.addon_order import nuvio_install_position
from app.services.db.playback_grants import (
    LinkConflict,
    account_lock,
    bind,
    db,
    exact_user,
    grants,
    identity_digest,
    private_hint,
    selector,
)
from app.services.db.install_links import mark_install_delivered
from app.services.db.write_leases import claim_write_lease, release_write_lease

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

PROVIDER = "nuvio"
logger = get_logger("auth")


@auth_bp.post("/connect-nuvio/start")
async def start_nuvio_signin():
    try:
        data = await payload()
        target, signin_uid = connection_target(data)
        if not nuvio.browser_config():
            return response(503)
        if not limit_attempt(f"{PROVIDER}-start"):
            return response(429)
        binding = session.get("nuvio_attempt_binding") or token_urlsafe(24)
        session["nuvio_attempt_binding"] = binding
        nonce = token_urlsafe(24)
        attempts = db.get_collection("nuvio_signin_attempts")
        attempts.delete_many({"binding": binding})
        attempts.insert_one({
            "_id": identity_digest(nonce), "binding": binding, "target_uid": target, "signin_uid": signin_uid,
            "expires_at": datetime.now(UTC) + timedelta(minutes=5),
        })
        return response(ok=True, attempt=nonce)
    except Exception as error:
        return connect_error(error)


@auth_bp.post("/connect-nuvio")
async def connect_nuvio():
    try:
        data = await payload()
        target, signin_uid = connection_target(data)
        binding = session.get("nuvio_attempt_binding")
        if not binding:
            return response(403)
        if not limit_attempt(PROVIDER):
            return response(429)
        index = data.get("profile_index")
        if type(index) is not int or not 1 <= index <= 6:
            raise ValueError()
        profile_id = field(data, "profile_id", 40)
        if profile_id != nuvio.DEFAULT_PROFILE_ID:
            profile_id = nuvio.uuid(profile_id)
        access = field(data, "access_token", 12000)
        refresh = field(data, "refresh_token", 5000)
        attempt = field(data, "attempt", 100)
        config = nuvio.browser_config()
        if not config:
            return response(503)
        attempts = db.get_collection("nuvio_signin_attempts")
        if not attempts.find_one_and_delete({
            "_id": identity_digest(attempt), "binding": binding, "target_uid": target, "signin_uid": signin_uid,
            "expires_at": {"$gt": datetime.now(UTC)},
        }):
            return response(409)
        session.pop("nuvio_attempt_binding", None)

        async with asyncio.timeout(38):
            account = await nuvio.get_user(access)
            account_id = account["id"]
            email = account.get("email")
            bucket = email.casefold().strip() if isinstance(email, str) and email else account_id
            if not limit_attempt(PROVIDER, f"account:{bucket}", ip=False):
                return response(429)
            profile = nuvio.select_profile(await nuvio.profiles(access, account_id), index, profile_id)
            rotated, auth_session = await nuvio.handoff(access, refresh, account_id)

        issuer = config["base"]
        identity = identity_digest(issuer, account_id, profile.id)
        nuvio_fields = {
            "account_id": account_id, "profile_id": profile.id, "profile_index": index, "profile_name": profile.name,
            "email_hint": private_hint(email), "session_id": auth_session, "issuer": issuer,
            "refresh_token": encrypt_credential(rotated.refresh_token), "refresh_revision": token_hex(16),
        }
        try:
            uid, created, enabled = bind(
                PROVIDER, identity, nuvio_fields, target, session.get(PROOF), expected_signin_uid=signin_uid,
            )
        except LinkConflict:
            claim_url = maybe_playback_claim(PROVIDER, identity, nuvio_fields, target, signin_uid)
            if claim_url:
                return {"ok": False, "error": FAILURE, "claim_url": claim_url}, 409, {"Cache-Control": "no-store"}
            raise
        current = grants(PROVIDER).find_one({
            "_id": uid, "identity": identity, "session_id": auth_session,
        }, {"link_id": 1})
        if current:
            nuvio_user_auth.remember_access(current["link_id"], rotated)
        finish_signin(PROVIDER, identity, uid, created, enabled)
        refresh_recommendations(uid)
        return response(ok=True, login_enabled=enabled)
    except Exception as error:
        return connect_error(error, "Nuvio profile")


@auth_bp.post("/disconnect-nuvio")
async def disconnect_nuvio():
    try:
        await payload()
        uid = target_uid()
        if not uid:
            return response(403)
        if await nuvio_user_auth.disconnect(uid, session.get(PROOF)):
            refresh_recommendations(uid)
        return response(ok=True, signed_in=after_disconnect(uid))
    except Exception as error:
        return connect_error(error)


def _installed(rows: list[dict], user: dict) -> bool:
    # A uid link only counts while it still works for this account (not after a link reset).
    return any(owns_manifest_url(row.get("url"), user) for row in rows)


async def _install(token: str, grant: dict, user: dict, confirmation: str, above: str = "", last: bool = False):
    account_id = grant["account_id"]
    profiles = await nuvio.profiles(token, account_id)
    profile = nuvio_user_auth.linked_profile(profiles, grant)
    if profile.uses_primary_addons and profile.index != 1:
        try:
            profile = nuvio.select_profile(profiles, 1)
        except nuvio.ProfileUnavailable:
            return response(ok=False, result="primary_unavailable")
        expected = identity_digest(grant["link_id"], profile.id)
        if confirmation != expected:
            return response(ok=False, result="confirm_primary", confirmation=expected, profile=profile.name)
    # Inheriting profiles can reach the same target. Serialize by upstream account and effective index.
    lease_key = f"nuvio-install:{identity_digest(grant['issuer'], account_id, profile.index)}"
    owner = claim_write_lease(lease_key, duration=35)
    if not owner:
        raise LinkConflict()
    try:
        async with asyncio.timeout(23):
            rows = await nuvio.addon_rows(token, account_id, profile.index)
            uid = str(user["uid"])
            with account_lock(uid):
                if target_uid() != uid:
                    raise LinkConflict()
                user = exact_user(uid)
                if not user or not grants(PROVIDER).find_one({**selector(grant), "expired": {"$ne": True}}, {"_id": 1}):
                    raise LinkConflict()
                if any(type(row.get("sort_order")) is not int or not isinstance(row.get("id"), str) for row in rows):
                    raise nuvio.NuvioError()
                matches = [row for row in rows if owns_manifest_url(row.get("url"), user)]
                if len(matches) > 1:
                    return response(ok=False, result="duplicates", profile=profile.name)
                if matches:
                    outcome = await _reinstall(token, account_id, profile.index, user, matches[0])
                    if outcome != "reinstalled":
                        return response(ok=False, result=outcome, profile=profile.name)
                else:
                    if user.get("catalog_only"):
                        # Catalog only serves no details, so it goes last and the user's rows keep their places.
                        position = max((row["sort_order"] for row in rows), default=-1) + 1
                    else:
                        # Just above the addon that would replace AniSync's details, last when none does,
                        # first when the browser couldn't tell.
                        position = await nuvio_install_position(token, rows, above_url=above, last=last)
                    try:
                        await nuvio.insert_addon(token, account_id, profile.index, manifest_url(user), position)
                    except nuvio.InvalidSession:
                        raise
                    except nuvio.NuvioError:
                        if not _installed(await nuvio.addon_rows(token, account_id, profile.index), user):
                            raise
                    outcome = "installed"
            remember_names(grant, user)
            mark_install_delivered(uid, PROVIDER)
            return response(ok=True, result=outcome, profile=profile.name)
    finally:
        try:
            release_write_lease(lease_key, owner)
        except Exception as error:
            logger.warning("Nuvio install lease release failed: %s", type(error).__name__)


@auth_bp.post("/nuvio/install")
async def install_nuvio():
    try:
        data = await payload()
        uid = target_uid()
        if not uid:
            return response(403)
        if not limit_attempt("nuvio-install"):
            return response(429)
        confirmation = field(data, "confirmation", 128, required=False)
        above = field(data, "above", 2048, required=False)
        last = data.get("last") is True
        user = exact_user(uid)
        grant = grants(PROVIDER).find_one({"_id": uid})
        if not user or not grant or grant.get("expired"):
            return response(409)
        return await nuvio_user_auth.with_access(grant, lambda token: _install(token, grant, user, confirmation, above, last))
    except Exception as error:
        return connect_error(error)
