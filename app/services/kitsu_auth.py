import asyncio
import time
from datetime import UTC, datetime, timedelta

import httpx
from pymongo.errors import DuplicateKeyError

from app.api import kitsu as kitsu_api
from app.lib.log import get_logger
from app.services.http import get_client
from config import Config, kitsu_login_enabled

logger = get_logger("auth")

# Note on Step 6 (what stays anonymous):

# Recommendations (recommendations/seeding.py), poster lookups (services/poster/id_resolver.py),
# discovery Kitsu fetchers and title fallback (id_resolver/remote.py) intentionally stay anonymous.

_REFRESH_LEASE_SECONDS = 15.0
_LEASE_WAIT_TIMEOUT = 8.0
_FAILURE_BACKOFF_SECONDS = 600.0  # 10 minutes

# In-memory token cache and login failure backoff state per worker
_mem_token: str | None = None
_mem_exp: datetime | None = None
_mem_service_user_id: str | None = None
_mem_service_username: str | None = None
_login_blocked_until: datetime | None = None
_token_lock = asyncio.Lock()


def _get_auth_col():
    from app.services.db import db

    return db.get_collection("kitsu_auth")


def _to_naive_utc(dt: datetime | None) -> datetime | None:
    if not dt or not isinstance(dt, datetime):
        return None
    if dt.tzinfo is not None:
        return dt.astimezone(UTC).replace(tzinfo=None)
    return dt


def invalidate_kitsu_token() -> None:
    """Flushes the active token from memory and MongoDB."""
    global _mem_token, _mem_exp, _mem_service_user_id, _mem_service_username
    _mem_token = None
    _mem_exp = None
    _mem_service_user_id = None
    _mem_service_username = None
    try:
        _get_auth_col().delete_one({"_id": "auth_token"})
    except Exception as e:
        logger.warning("Failed to delete kitsu_auth from Mongo: %s", type(e).__name__)


async def get_service_kitsu_user_id() -> str | None:
    """Return the Kitsu user id of the server's service account, or None if unavailable."""
    global _mem_service_user_id, _mem_service_username
    if not kitsu_login_enabled():
        return None
    username = (Config.KITSU_USERNAME or "").strip()
    if _mem_service_user_id and _mem_service_username == username:
        return _mem_service_user_id

    col = _get_auth_col()
    doc = None
    try:
        doc = col.find_one({"_id": "auth_token"})
    except Exception as e:
        logger.warning("Error reading kitsu_auth service id from Mongo: %s", type(e).__name__)

    if doc and doc.get("service_user_id") and doc.get("service_username") in (None, username):
        _mem_service_user_id = str(doc["service_user_id"])
        _mem_service_username = username
        return _mem_service_user_id

    # Only use an already-cached token; never trigger a password login just to check the guard.
    token = _mem_token or (doc.get("access_token") if doc else None)
    if not token:
        return None
    try:
        profile = await kitsu_api.get_self(token)
        service_id = str(profile["id"])
    except Exception as e:
        logger.debug("Could not resolve Kitsu service account id: %s", type(e).__name__)
        return None

    _mem_service_user_id = service_id
    _mem_service_username = username
    try:
        col.update_one(
            {"_id": "auth_token"},
            {"$set": {"service_user_id": service_id, "service_username": username}},
            upsert=True,
        )
    except Exception as e:
        logger.warning("Failed to save Kitsu service account id: %s", type(e).__name__)
    return service_id


async def get_kitsu_token(force_refresh: bool = False, rejected_token: str | None = None) -> str | None:
    """
    Retrieves a valid Kitsu Bearer token.
    Checks in-memory fast path, MongoDB (kitsu_auth), and renews/authenticates via OAuth.
    Valid token: returns if > 3 days remain.
    Renewing: tries grant_type=refresh_token first, then grant_type=password.
    Applies a 10-minute backoff after a failed login to avoid endpoint spam.
    Lease lock in Mongo coordinates multi-worker refreshes.
    """
    global _mem_token, _mem_exp, _login_blocked_until

    if not kitsu_login_enabled():
        return None

    now = datetime.now(UTC).replace(tzinfo=None)

    # 1. In-memory fast path
    if not force_refresh and _mem_token and _mem_exp and (_mem_exp - now) > timedelta(days=3):
        return _mem_token

    # 2. In-memory failure backoff
    if _login_blocked_until and _login_blocked_until > now:
        return None

    async with _token_lock:
        now = datetime.now(UTC).replace(tzinfo=None)
        if not force_refresh and _mem_token and _mem_exp and (_mem_exp - now) > timedelta(days=3):
            return _mem_token

        if _login_blocked_until and _login_blocked_until > now:
            return None

        col = _get_auth_col()

        # 3. Check MongoDB doc for backoff and valid token
        try:
            doc = col.find_one({"_id": "auth_token"})
        except Exception as e:
            logger.warning("Error reading kitsu_auth from Mongo: %s", type(e).__name__)
            doc = None

        if doc:
            last_fail = _to_naive_utc(doc.get("last_failure_at"))
            if last_fail and (now - last_fail).total_seconds() < _FAILURE_BACKOFF_SECONDS:
                _login_blocked_until = last_fail + timedelta(seconds=_FAILURE_BACKOFF_SECONDS)
                return None

            if not force_refresh and doc.get("access_token") and doc.get("expires_at"):
                exp = _to_naive_utc(doc["expires_at"])
                if exp and (exp - now) > timedelta(days=3):
                    _mem_token = str(doc["access_token"])
                    _mem_exp = exp
                    return _mem_token

        rejected = None
        if force_refresh:
            rejected = rejected_token or _mem_token or (
                str(doc["access_token"]) if doc and doc.get("access_token") else None
            )

        # 4. Multi-worker lease coordination
        now_ts = time.time()
        lease_acquired = False
        try:
            res = col.update_one(
                {
                    "_id": "auth_token",
                    "$or": [
                        {"refresh_lock_until": {"$exists": False}},
                        {"refresh_lock_until": {"$lt": now_ts}},
                    ],
                },
                {"$set": {"refresh_lock_until": now_ts + _REFRESH_LEASE_SECONDS}},
                upsert=True,
            )
            lease_acquired = bool(res.matched_count or res.upserted_id)
        except DuplicateKeyError:
            # The doc exists and another worker's lease is still active: the filter didn't match, so the upsert
            # tried to insert a second auth_token doc.
            lease_acquired = False
        except Exception as e:
            logger.debug("Could not acquire kitsu_auth lease: %s", type(e).__name__)
            lease_acquired = True  # Proceed anyway on a real Mongo glitch

        if not lease_acquired:
            # Another worker holds the lease; wait up to 8s and re-check
            start_wait = time.monotonic()
            while time.monotonic() - start_wait < _LEASE_WAIT_TIMEOUT:
                await asyncio.sleep(0.4)
                try:
                    doc = col.find_one({"_id": "auth_token"})
                    if doc and doc.get("access_token") and doc.get("expires_at"):
                        candidate = str(doc["access_token"])
                        if not (rejected and candidate == rejected):
                            exp = _to_naive_utc(doc["expires_at"])
                            now = datetime.now(UTC).replace(tzinfo=None)
                            if exp and (exp - now) > timedelta(days=3):
                                _mem_token = candidate
                                _mem_exp = exp
                                return _mem_token
                    # If lock has expired or released, try taking it
                    if not doc or not doc.get("refresh_lock_until") or doc["refresh_lock_until"] < time.time():
                        break
                except Exception:
                    break

        # 5. Perform renewal or password login (re-read: another worker may have rotated the refresh token meanwhile)
        if not lease_acquired:
            try:
                doc = col.find_one({"_id": "auth_token"}) or doc
            except Exception:
                pass
        client = get_client()
        refresh_token = doc.get("refresh_token") if doc else None
        token_data = None
        renew_ok = False

        # Try refresh token grant first if available
        if refresh_token:
            try:
                token_data = await kitsu_api.refresh(refresh_token, client=client)
                renew_ok = True
            except kitsu_api.KitsuOAuthError as error:
                logger.debug("Kitsu token refresh failed (HTTP %s), falling back to password login", error.status)
            except Exception as error:
                logger.debug("Kitsu token refresh request error: %s, falling back to password login", type(error).__name__)

        # Fallback to password login
        if not renew_ok:
            try:
                token_data = await kitsu_api.password_login(Config.KITSU_USERNAME, Config.KITSU_PASSWORD, client=client)
            except kitsu_api.KitsuOAuthError as error:
                logger.warning("Kitsu login failed (HTTP %s)", error.status)
            except Exception as error:
                logger.warning("Kitsu login failed: %s", type(error).__name__)

        # 6. Handle success or failure
        now_dt = datetime.now(UTC).replace(tzinfo=None)
        if token_data and token_data.get("access_token"):
            new_access_token = str(token_data["access_token"])
            new_refresh_token = str(token_data.get("refresh_token") or (refresh_token if renew_ok else "") or "")
            expires_in = int(token_data.get("expires_in") or 2592000)
            exp_dt = now_dt + timedelta(seconds=expires_in)

            days = max(1, expires_in // 86400)
            logger.info("Kitsu login ok, expires in %d days", days)

            _mem_token = new_access_token
            _mem_exp = exp_dt
            _login_blocked_until = None
            service_username = (Config.KITSU_USERNAME or "").strip()
            existing_service_id = (
                doc.get("service_user_id")
                if doc and doc.get("service_username") == service_username
                else None
            )
            if not existing_service_id:
                try:
                    profile = await kitsu_api.get_self(new_access_token)
                    existing_service_id = str(profile["id"])
                except Exception:
                    existing_service_id = None
            if existing_service_id:
                global _mem_service_user_id, _mem_service_username
                _mem_service_user_id = str(existing_service_id)
                _mem_service_username = service_username

            set_fields = {
                "access_token": new_access_token,
                "refresh_token": new_refresh_token,
                "expires_at": exp_dt,
                "updated_at": now_dt,
                "service_username": service_username,
            }
            unset_fields = {
                "refresh_lock_until": "",
                "last_failure_at": "",
            }
            if existing_service_id:
                set_fields["service_user_id"] = str(existing_service_id)
            else:
                unset_fields["service_user_id"] = ""

            try:
                col.update_one(
                    {"_id": "auth_token"},
                    {"$set": set_fields, "$unset": unset_fields},
                    upsert=True,
                )
            except Exception as ex:
                logger.warning("Failed to save kitsu_auth to Mongo: %s", type(ex).__name__)

            return _mem_token
        else:
            # Login failed: record failure backoff
            _login_blocked_until = now_dt + timedelta(seconds=_FAILURE_BACKOFF_SECONDS)
            try:
                col.update_one(
                    {"_id": "auth_token"},
                    {
                        "$set": {"last_failure_at": now_dt},
                        "$unset": {"refresh_lock_until": ""},
                    },
                    upsert=True,
                )
            except Exception as ex:
                logger.warning("Failed to record kitsu_auth failure to Mongo: %s", type(ex).__name__)
            return None


async def kitsu_authed_get(url: str, params: dict | None = None, timeout: float = 8.0) -> httpx.Response | None:
    """
    Sends an authenticated GET request to Kitsu with Bearer token.
    On 401 Unauthorized, forces a token refresh and retries once.
    Returns the httpx.Response, or None when login is unavailable.
    """
    if not kitsu_login_enabled():
        return None

    token = await get_kitsu_token(force_refresh=False)
    if not token:
        return None

    client = get_client()
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.api+json",
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    }
    try:
        resp = await client.get(url, params=params, headers=headers, timeout=timeout)
        if resp.status_code == 401:
            logger.info("Kitsu returned 401 Unauthorized: refreshing token and retrying once")
            new_token = await get_kitsu_token(force_refresh=True, rejected_token=token)
            if not new_token:
                return None
            headers["Authorization"] = f"Bearer {new_token}"
            resp = await client.get(url, params=params, headers=headers, timeout=timeout)
        return resp
    except Exception as e:
        logger.debug("Kitsu authenticated request failed: %s", type(e).__name__)
        return None

