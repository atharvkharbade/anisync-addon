"""Refresh Nuvio grants with Mongo serialization and local, short-lived access tokens."""
import asyncio
from collections import OrderedDict
from datetime import UTC, datetime, timedelta
from secrets import token_hex
from time import monotonic

from pymongo.errors import DuplicateKeyError

from app.services.crypto import decrypt_credential, encrypt_credential
from app.api import nuvio
from app.lib.log import get_logger
from app.services.db.playback_grants import expire, grants, identity_digest, selector, unlink
from app.services.db.write_leases import release_write_lease, wait_for_write_lease

logger = get_logger("auth")
PROVIDER = "nuvio"
_access: OrderedDict[str, tuple[str, float]] = OrderedDict()


def remember_access(link_id: str, result: nuvio.AccessSession) -> None:
    _access[link_id] = (result.access_token, monotonic() + min(900, max(0, result.expires_in - 30)))
    _access.move_to_end(link_id)
    if len(_access) > 256:
        _access.popitem(last=False)


def _read(grant: dict) -> dict:
    config = nuvio.browser_config()
    if not config or config["base"] != grant["issuer"]:
        raise nuvio.ProfileUnavailable()
    current = grants(PROVIDER).find_one({**selector(grant), "expired": {"$ne": True}})
    if not current:
        raise nuvio.InvalidSession()
    return current


def stored_refresh_token(grant: dict) -> str:
    """Refresh tokens are stored encrypted; a grant saved before that holds the raw token."""
    value = grant.get("refresh_token") or ""
    return decrypt_credential(value) or value


def linked_profile(profiles: list[nuvio.Profile], grant: dict) -> nuvio.Profile:
    try:
        if grant["profile_id"] == nuvio.DEFAULT_PROFILE_ID and grant["profile_index"] == 1:
            # Linked before any profile existed: Nuvio's first created profile keeps index 1 and its data.
            profile = nuvio.select_profile(profiles, 1)
            if profile.id != nuvio.DEFAULT_PROFILE_ID:
                # Sign-in derives the login identity from the profile ID, so move both together;
                # otherwise the next sign-in to this profile wouldn't find this account.
                changes = {"profile_id": profile.id}
                if grant.get("issuer") and grant.get("account_id"):
                    changes["identity"] = identity_digest(grant["issuer"], grant["account_id"], profile.id)
                match = {**selector(grant), "profile_id": nuvio.DEFAULT_PROFILE_ID}
                try:
                    grants(PROVIDER).update_one(match, {"$set": changes})
                except DuplicateKeyError:
                    # Another account already signed in to this profile; keep this grant's identity.
                    changes.pop("identity", None)
                    grants(PROVIDER).update_one(match, {"$set": changes})
                grant.update(changes)
            return profile
        return nuvio.select_profile(profiles, grant["profile_index"], grant["profile_id"])
    except nuvio.ProfileUnavailable:
        expire(PROVIDER, grant)
        raise


def _cached(link_id: str) -> str | None:
    value = _access.get(link_id)
    if value and value[1] > monotonic():
        return value[0]
    _access.pop(link_id, None)
    return None


async def access_token(grant: dict, *, rejected_token: str | None = None) -> str:
    current = _read(grant)
    link_id = current["link_id"]
    token = _cached(link_id)
    if token and token != rejected_token:
        return token

    lease_key = f"nuvio-refresh:{current['_id']}"
    owner = await wait_for_write_lease(lease_key, wait=4)
    if not owner:
        raise nuvio.NuvioError()
    try:
        current = _read(grant)
        token = _cached(link_id)
        if token and token != rejected_token:
            return token
        retry = current.get("refresh_retry_at")
        if retry and retry.replace(tzinfo=UTC) > datetime.now(UTC):
            raise nuvio.NuvioError()
        return await _refresh_current(current)
    finally:
        _release(lease_key, owner)


async def _refresh_current(grant: dict) -> str:
    condition = {**selector(grant), "refresh_revision": grant["refresh_revision"], "expired": {"$ne": True}}
    try:
        rotated = await nuvio.refresh(stored_refresh_token(grant))
        # The session claim in a token issued to this verified refresh grant must stay scoped.
        if nuvio.verified_session_id(rotated.access_token) != grant["session_id"]:
            raise nuvio.RejectedRefresh()
    except nuvio.RejectedRefresh:
        _access.pop(grant["link_id"], None)
        expire(PROVIDER, grant, conditions={"refresh_revision": grant["refresh_revision"]})
        raise
    except (nuvio.NuvioError, TimeoutError):
        grants(PROVIDER).update_one(condition, {"$set": {"refresh_retry_at": datetime.now(UTC) + timedelta(seconds=60)}})
        raise
    if not grants(PROVIDER).update_one(condition, {
        "$set": {"refresh_token": encrypt_credential(rotated.refresh_token), "refresh_revision": token_hex(16)},
        "$unset": {"refresh_retry_at": ""},
    }).matched_count:
        raise nuvio.InvalidSession()
    remember_access(grant["link_id"], rotated)
    return rotated.access_token


async def with_access[T](grant: dict, operation) -> T:
    token = await access_token(grant)
    try:
        return await operation(token)
    except nuvio.InvalidSession:
        return await operation(await access_token(grant, rejected_token=token))


def _release(key: str, owner: str) -> None:
    try:
        release_write_lease(key, owner)
    except Exception as error:
        logger.warning("Nuvio refresh lease release failed: %s", type(error).__name__)


_BG_LOGOUT_TASKS: set[asyncio.Task] = set()


async def _logout_nuvio_bg(uid: str, grant: dict, token: str | None) -> None:
    lease_key = f"nuvio-refresh:{uid}"
    owner = None
    try:
        try:
            owner = await wait_for_write_lease(lease_key, wait=1)
        except Exception as error:
            logger.warning("Nuvio refresh lease unavailable on disconnect: %s", type(error).__name__)
        if not owner:
            return
        async with asyncio.timeout(24):
            if not token:
                token = (await nuvio.refresh(stored_refresh_token(grant))).access_token
            if nuvio.verified_session_id(token) == grant["session_id"]:
                await nuvio.logout(token)
    except Exception as error:
        logger.warning("Nuvio logout failed: %s", type(error).__name__)
    finally:
        if owner:
            _release(lease_key, owner)


async def disconnect(uid: str, proof) -> dict | None:
    grant = unlink(PROVIDER, uid, proof)
    if not grant:
        return None
    token = _cached(grant["link_id"])
    _access.pop(grant["link_id"], None)
    config = nuvio.browser_config()
    if config and config["base"] == grant["issuer"]:
        task = asyncio.create_task(_logout_nuvio_bg(uid, grant, token))
        _BG_LOGOUT_TASKS.add(task)
        task.add_done_callback(_BG_LOGOUT_TASKS.discard)
    return grant
