import asyncio
import time
from collections import defaultdict
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from secrets import token_hex

from app.lib.log import get_logger
from app.lib.simkl_credentials import simkl_version_for_token

from .connection import users_collection
from .users import get_user, observed_user_fields, update_user_fields
from .watchlist import invalidate_user_watchlist_cache

logger = get_logger("auth")

_mal_refresh_locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
_simkl_refresh_locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)


def is_anilist_in_cooldown(user: dict) -> bool:
    """Check if AniList calls are in a temporary cooldown due to a recent authentication error."""
    last_error_at = user.get("anilist_last_auth_error_at")
    if last_error_at:
        # Cooldown duration: 2 hours (7200 seconds)
        if time.time() - last_error_at < 7200:
            return True
    return False


ANILIST_RATE_LIMIT_MIN_SECONDS = 30
ANILIST_RATE_LIMIT_MAX_SECONDS = 120
ANILIST_RATE_LIMIT_DEFAULT_SECONDS = 60


def anilist_rate_limit_seconds(retry_after: str | None) -> int:
    """Pause length after a 429: Retry-After when given, clamped to 30-120 s."""
    seconds = int(retry_after) if retry_after and retry_after.isdigit() else ANILIST_RATE_LIMIT_DEFAULT_SECONDS
    return max(ANILIST_RATE_LIMIT_MIN_SECONDS, min(ANILIST_RATE_LIMIT_MAX_SECONDS, seconds))


def set_anilist_rate_limited(user_id: str, seconds: int) -> float:
    """Pause this user's AniList status lookups. Separate from the auth-error cooldown.

    $max keeps the later end time when two 429s land at once."""
    until = time.time() + seconds
    try:
        users_collection.update_one({"uid": str(user_id)}, {"$max": {"anilist_rate_limited_until": until}})
    except Exception as e:
        logger.error("Failed to store AniList rate-limit pause: %s", type(e).__name__)
    return until


def is_anilist_rate_limited(user: dict) -> bool:
    until = user.get("anilist_rate_limited_until")
    return isinstance(until, (int, float)) and until > time.time()


SIMKL_RATE_LIMIT_DEFAULT_SECONDS = 15 * 60
SIMKL_RATE_LIMIT_MAX_SECONDS = 24 * 3600
SIMKL_BUDGET_RECORD_THRESHOLD = 100
SIMKL_BUDGET_LOW_THRESHOLD = 50
SIMKL_BUDGET_STALE_SECONDS = 6 * 3600


def simkl_rate_limit_seconds(retry_after: int | str | None) -> int:
    """Pause length after a Simkl 429: Retry-After when given, else 15 min, capped at 24 h."""
    if isinstance(retry_after, str):
        from app.api.simkl import parse_retry_after

        seconds = parse_retry_after(retry_after)
    elif isinstance(retry_after, (int, float)):
        seconds = int(retry_after)
    else:
        seconds = None
    if seconds is None or seconds <= 0:
        seconds = SIMKL_RATE_LIMIT_DEFAULT_SECONDS
    return min(SIMKL_RATE_LIMIT_MAX_SECONDS, seconds)


def _simkl_account_id(uid: str, simkl_id: str | int | None = None) -> str:
    if simkl_id is not None:
        return str(simkl_id).strip()
    try:
        doc = users_collection.find_one({"uid": str(uid)}, {"simkl_id": 1}) or {}
        val = doc.get("simkl_id")
        return str(val).strip() if val is not None else ""
    except Exception:
        return ""


def simkl_account_id(uid: str) -> str:
    """The Simkl account connected right now; read it before a call so a later switch can't be paused."""
    return _simkl_account_id(str(uid))


def _simkl_id_filter(sid: str) -> dict:
    # Older connections may store a numeric ID.
    if not sid:
        return {"$in": [None, ""]}
    if sid.isdecimal() and len(sid) < 19:
        return {"$in": [sid, int(sid)]}
    return {"$eq": sid}


def set_simkl_rate_limited(
    uid: str,
    simkl_id: str | int | None,
    seconds: int | str | None,
    *,
    error_code: str | None = None,
    remaining: int | None = None,
) -> float:
    """Pause Simkl calls for this user's connected Simkl account.

    Never shortens an existing pause for the same Simkl account.
    """
    uid_str = str(uid)
    sid = _simkl_account_id(uid_str, simkl_id)
    clamped = simkl_rate_limit_seconds(seconds)
    until = time.time() + clamped
    try:
        # One conditional write: a pause for this account only ever grows, even with 429s racing.
        users_collection.update_one(
            {
                "uid": uid_str,
                "$or": [
                    {"simkl_rate_limited_id": {"$exists": False}},
                    {"simkl_rate_limited_id": sid, "simkl_rate_limited_until": {"$not": {"$gte": until}}},
                    # Only the connected account can replace another account's pause.
                    {"simkl_id": _simkl_id_filter(sid), "simkl_rate_limited_id": {"$ne": sid}},
                ],
            },
            {"$set": {"simkl_rate_limited_until": until, "simkl_rate_limited_id": sid}},
        )
    except Exception as e:
        logger.error("Failed to store Simkl rate-limit pause: %s", type(e).__name__)
    logger.warning(
        "Simkl rate limited u:%s error=%s pause=%ss remaining=%s",
        uid_str[:4],
        error_code or "unknown",
        clamped,
        remaining if remaining is not None else "unknown",
    )
    return until


_SIMKL_LIMIT_FIELDS = {
    "simkl_id": 1, "simkl_rate_limited_until": 1, "simkl_rate_limited_id": 1,
    "simkl_budget_remaining": 1, "simkl_budget_at": 1, "simkl_budget_reset_at": 1, "simkl_budget_id": 1,
}


def _read_simkl_limits(uid: str) -> dict | None:
    try:
        return users_collection.find_one({"uid": str(uid)}, _SIMKL_LIMIT_FIELDS)
    except Exception as e:
        logger.debug("Could not read Simkl limit state: %s", type(e).__name__)
        return None


def _pause_from(doc: dict | None) -> float | None:
    if not doc:
        return None
    until = doc.get("simkl_rate_limited_until")
    if not isinstance(until, (int, float)) or until <= time.time():
        return None
    # The pause belongs to the Simkl account it was set for.
    if str(doc.get("simkl_id") or "").strip() != str(doc.get("simkl_rate_limited_id") or "").strip():
        return None
    return float(until)


def _budget_low_from(doc: dict | None) -> bool:
    if not doc:
        return False
    remaining = doc.get("simkl_budget_remaining")
    if not isinstance(remaining, (int, float)) or remaining >= SIMKL_BUDGET_LOW_THRESHOLD:
        return False
    if str(doc.get("simkl_id") or "").strip() != str(doc.get("simkl_budget_id") or "").strip():
        return False
    now = time.time()
    reset_at = doc.get("simkl_budget_reset_at")
    if isinstance(reset_at, (int, float)) and now >= reset_at:
        return False
    recorded_at = doc.get("simkl_budget_at")
    return isinstance(recorded_at, (int, float)) and now - recorded_at < SIMKL_BUDGET_STALE_SECONDS


def simkl_limits(uid: str) -> tuple[float | None, bool]:
    """(pause end or None, budget low) for the user's current Simkl account, from one read."""
    doc = _read_simkl_limits(uid)
    return _pause_from(doc), _budget_low_from(doc)


def simkl_pause_until(uid: str) -> float | None:
    """Return the active Simkl pause end timestamp for the user's current Simkl account, or None."""
    return _pause_from(_read_simkl_limits(uid))


# uid -> account and time of the last healthy budget check in this worker.
_budget_cleared_at: dict[str, tuple[str, float]] = {}
_BUDGET_CLEAR_EVERY = 300


def record_simkl_budget(
    uid: str,
    remaining: int | None,
    *,
    reset_at: float | None = None,
    simkl_id: str | int | None = None,
) -> None:
    """Track x-ratelimit-remaining when under 100; clear a saved low value once a reply shows 100+."""
    if remaining is None:
        return
    uid_str = str(uid)
    account = str(simkl_id).strip() if simkl_id is not None else ""
    last_account, cleared_at = _budget_cleared_at.get(uid_str, ("", 0.0))
    now = time.time()
    if remaining >= SIMKL_BUDGET_RECORD_THRESHOLD and account == last_account and now - cleared_at < _BUDGET_CLEAR_EVERY:
        # Cleared recently in this worker: skip a write that would change nothing.
        return
    try:
        scope: dict = {"uid": uid_str}
        if simkl_id is not None:
            scope["simkl_id"] = _simkl_id_filter(account)
        if remaining < SIMKL_BUDGET_RECORD_THRESHOLD:
            _budget_cleared_at.pop(uid_str, None)
            sid = _simkl_account_id(uid_str, simkl_id)
            set_fields: dict = {
                "simkl_budget_remaining": int(remaining),
                "simkl_budget_at": time.time(),
                "simkl_budget_id": sid,
            }
            update: dict = {"$set": set_fields}
            if reset_at is not None:
                set_fields["simkl_budget_reset_at"] = float(reset_at)
            else:
                update["$unset"] = {"simkl_budget_reset_at": ""}
            users_collection.update_one(scope, update)
        else:
            users_collection.update_one(
                {**scope, "simkl_budget_remaining": {"$exists": True}},
                {
                    "$unset": {
                        "simkl_budget_remaining": "",
                        "simkl_budget_at": "",
                        "simkl_budget_reset_at": "",
                        "simkl_budget_id": "",
                    }
                },
            )
            if len(_budget_cleared_at) >= 10_000:
                _budget_cleared_at.clear()
            _budget_cleared_at[uid_str] = (account, now)
    except Exception as e:
        logger.debug("Could not update Simkl budget state: %s", type(e).__name__)


def is_simkl_budget_low(uid: str) -> bool:
    """True when the user's remaining Simkl daily budget is under 50 and still fresh."""
    return _budget_low_from(_read_simkl_limits(uid))


def reset_anilist_error_counter(user_id: str):
    """Reset the AniList consecutive auth error counter to 0 on success."""
    try:
        user = get_user(user_id)
        if user and (user.get("anilist_consecutive_auth_errors", 0) > 0 or "anilist_last_auth_error_at" in user):
            canonical_uid = str(user.get("uid") or user_id)
            update_user_fields(
                canonical_uid,
                set_fields={"anilist_consecutive_auth_errors": 0},
                unset_fields=["anilist_last_auth_error_at"],
            )
            logger.info("Reset AniList auth error counter")
    except Exception as e:
        logger.error("Failed to reset AniList error counter: %s", type(e).__name__)


def handle_invalid_anilist_token(user_id: str):
    """Handles an invalid AniList token. Instead of disconnecting immediately,
    it tracks consecutive failures and puts the account in a temporary cooldown.
    After 3 consecutive failures, it permanently disconnects the account.
    """
    try:
        user = get_user(user_id)
        if not user or not user.get("anilist_token"):
            return

        canonical_uid = str(user.get("uid") or user_id)
        consecutive_errors = user.get("anilist_consecutive_auth_errors", 0) + 1

        if consecutive_errors >= 3:
            logger.warning("AniList token failed 3 consecutive times. Automatically marking expired")
            update_user_fields(
                canonical_uid,
                set_fields={
                    "anilist_enabled": False,
                    "anilist_consecutive_auth_errors": 0,
                    "anilist_token_expired": True,
                    "anilist_expired_at": time.time(),
                },
                unset_fields=["anilist_last_auth_error_at"],
            )
            invalidate_user_watchlist_cache(canonical_uid)
        else:
            logger.warning("AniList token invalid error (attempt %d/3). Entering 2-hour cooldown.", consecutive_errors)
            update_user_fields(
                canonical_uid,
                set_fields={
                    "anilist_consecutive_auth_errors": consecutive_errors,
                    "anilist_last_auth_error_at": time.time(),
                },
            )
    except Exception as e:
        logger.error("Failed to handle invalid AniList token: %s", type(e).__name__)


_REFRESH_LEASE_SECONDS = 30
_REFRESH_WAIT_SECONDS = 8.0


def _acquire_refresh_lease(
    uid: str, provider: str, *, fail_closed: bool = False, collection=None, selector: dict | None = None
) -> str | None:
    """Cross-process refresh lease stored on the user document.

    A current lease returns None. By default a missing document or Mongo error lets
    the caller proceed without a lease. Strict callers propagate Mongo errors.
    """
    collection = users_collection if collection is None else collection
    selector = {"uid": uid} if selector is None else selector
    until_field = f"{provider}_refresh_lock_until"
    owner_field = f"{provider}_refresh_lock_owner"
    owner = token_hex(16)
    now_ts = time.time()
    try:
        res = collection.update_one(
            {
                **selector,
                "$or": [
                    {until_field: {"$exists": False}},
                    {until_field: {"$lt": now_ts}},
                ],
            },
            {"$set": {until_field: now_ts + _REFRESH_LEASE_SECONDS, owner_field: owner}},
        )
        if res.matched_count:
            return owner
        held = collection.find_one({**selector, until_field: {"$gte": now_ts}}, {"_id": 1})
        if held is not None:
            return None
    except Exception as error:
        if fail_closed:
            raise
        logger.warning("%s refresh lease unavailable, refreshing without it: %s", provider, type(error).__name__)
    return None if fail_closed else owner


def _release_refresh_lease(
    uid: str, provider: str, owner: str, *, collection=None, selector: dict | None = None
) -> None:
    collection = users_collection if collection is None else collection
    selector = {"uid": uid} if selector is None else selector
    owner_field = f"{provider}_refresh_lock_owner"
    try:
        collection.update_one(
            {**selector, owner_field: owner},
            {"$unset": {f"{provider}_refresh_lock_until": "", owner_field: ""}},
        )
    except Exception:
        pass


def _usable_mal_token(user: dict | None) -> str | None:
    """The stored access token if it has not actually expired yet (inside the 2-hour pre-refresh window)."""
    if not user or user.get("mal_token_expired") or not user.get("mal_access_token"):
        return None
    expiry = user.get("mal_expires_at")
    if expiry and datetime.now(UTC).replace(tzinfo=None) >= expiry:
        return None
    return user.get("mal_access_token")


async def _wait_for_other_refresh(
    uid: str,
    provider: str,
    changed: Callable[[dict], bool],
    usable_token: Callable[[dict | None], str | None],
) -> str | None:
    """Wait for a refresh. Simkl must check its access token since its refresh token does not rotate."""
    deadline = time.monotonic() + _REFRESH_WAIT_SECONDS
    while time.monotonic() < deadline:
        await asyncio.sleep(0.25)
        user = get_user(uid)
        if not user or user.get(f"{provider}_token_expired"):
            return None
        if changed(user):
            return usable_token(user)
        if not user.get(f"{provider}_refresh_lock_until"):
            break
    return usable_token(get_user(uid))


async def get_or_refresh_mal_token(user_id: str, force: bool = False) -> str | None:
    """Gets the MAL access token for a user. If it's expired or close to expiring (or force=True),
    attempts to refresh it. If refreshing fails, marks MAL as expired.
    Serialised per canonical uid: an asyncio lock inside this worker plus a Mongo lease across workers.
    """
    try:
        user = get_user(user_id)
        if not user or not user.get("mal_access_token") or not user.get("mal_refresh_token"):
            return None

        # If already marked expired, do not attempt to refresh or use
        if user.get("mal_token_expired"):
            return None

        canonical_uid = str(user.get("uid") or user_id)

        async with _mal_refresh_locks[canonical_uid]:
            # Double-checked locking: re-read the user inside the lock before deciding to refresh
            user = get_user(canonical_uid)
            if not user or not user.get("mal_access_token") or not user.get("mal_refresh_token"):
                return None
            if user.get("mal_token_expired"):
                return None

            expiry = user.get("mal_expires_at")
            now = datetime.now(UTC).replace(tzinfo=None)
            if not force and not (expiry and now >= expiry - timedelta(hours=2)):
                return user.get("mal_access_token")

            used_refresh_token = user["mal_refresh_token"]
            owner = _acquire_refresh_lease(canonical_uid, "mal")
            if owner is None:

                def changed(latest: dict) -> bool:
                    return latest.get("mal_refresh_token") != used_refresh_token

                def usable_token(latest: dict | None) -> str | None:
                    # A rotated token was just issued. Apply the expiry check to the old fallback token.
                    if latest and not latest.get("mal_token_expired") and changed(latest):
                        return latest.get("mal_access_token")
                    return _usable_mal_token(latest)

                return await _wait_for_other_refresh(
                    canonical_uid,
                    "mal",
                    changed,
                    usable_token,
                )

            from app.api import mal as mal_api

            expected = {}
            try:
                # Re-read after taking the lease: another worker may have just finished
                fresh = get_user(canonical_uid)
                if not fresh:
                    return None
                if fresh.get("mal_refresh_token") != used_refresh_token:
                    return fresh.get("mal_access_token")
                if fresh.get("mal_refresh_lock_owner") not in (None, owner):
                    return _usable_mal_token(fresh)
                expected = observed_user_fields(fresh, ("mal_access_token", "mal_refresh_token", "mal_refresh_lock_owner"))
                if "_id" in fresh:
                    expected["_id"] = fresh["_id"]

                logger.info("Auto-refreshing MAL token")
                token_data = await mal_api.refresh_token(used_refresh_token)
                saved = update_user_fields(
                    canonical_uid,
                    set_fields={
                        "mal_access_token": token_data["access_token"],
                        "mal_refresh_token": token_data["refresh_token"],
                        "mal_expires_at": now + timedelta(seconds=token_data["expires_in"]),
                        "mal_consecutive_auth_errors": 0,
                    },
                    unset_fields=["mal_token_expired", "mal_expired_at", "mal_last_auth_error_at"],
                    expected=expected,
                )
                return token_data["access_token"] if saved else _usable_mal_token(get_user(canonical_uid))
            except Exception as e:
                # If someone else rotated the token meanwhile, theirs is valid: don't disconnect the user
                latest = get_user(canonical_uid)
                if latest and latest.get("mal_refresh_token") and latest.get("mal_refresh_token") != used_refresh_token:
                    logger.info("MAL refresh lost a race but another refresh succeeded; using it")
                    return latest.get("mal_access_token")
                logger.error("Failed to auto-refresh MAL token: %s", type(e).__name__)
                if not isinstance(e, mal_api.MalTokenInvalidError):
                    # Timeouts and MAL 5xx are temporary: keep the grant and use the current token while valid.
                    return _usable_mal_token(latest)
                # MAL rejected the refresh token: mark the connection expired.
                if expected and update_user_fields(
                    canonical_uid,
                    set_fields={
                        "mal_enabled": False,
                        "mal_consecutive_auth_errors": 0,
                        "mal_token_expired": True,
                        "mal_expired_at": time.time(),
                    },
                    unset_fields=["mal_last_auth_error_at"],
                    expected=expected,
                ):
                    invalidate_user_watchlist_cache(canonical_uid)
                return None
            finally:
                _release_refresh_lease(canonical_uid, "mal", owner)
    except Exception as e:
        logger.error("Error in get_or_refresh_mal_token: %s", type(e).__name__)
        return None


def reset_mal_error_counter(user_id: str):
    """Reset the MAL consecutive auth error counter to 0 on success."""
    try:
        user = get_user(user_id)
        if user and (user.get("mal_consecutive_auth_errors", 0) > 0 or "mal_last_auth_error_at" in user):
            canonical_uid = str(user.get("uid") or user_id)
            update_user_fields(
                canonical_uid,
                set_fields={"mal_consecutive_auth_errors": 0},
                unset_fields=["mal_last_auth_error_at"],
            )
            logger.info("Reset MAL auth error counter")
    except Exception as e:
        logger.error("Failed to reset MAL error counter: %s", type(e).__name__)


def handle_invalid_mal_token(user_id: str):
    """Handles an invalid MAL token (401/403). Tracks consecutive errors and
    marks expired after 3 failures.
    """
    try:
        user = get_user(user_id)
        if not user or not user.get("mal_access_token"):
            return

        canonical_uid = str(user.get("uid") or user_id)
        consecutive_errors = user.get("mal_consecutive_auth_errors", 0) + 1
        forced_expiry = datetime.now(UTC).replace(tzinfo=None) - timedelta(seconds=1)

        if consecutive_errors >= 3:
            logger.warning("MAL token failed 3 consecutive times. Automatically marking expired")
            update_user_fields(
                canonical_uid,
                set_fields={
                    "mal_enabled": False,
                    "mal_consecutive_auth_errors": 0,
                    "mal_token_expired": True,
                    "mal_expired_at": time.time(),
                    "mal_expires_at": forced_expiry,
                },
                unset_fields=["mal_last_auth_error_at"],
            )
            invalidate_user_watchlist_cache(canonical_uid)
        else:
            logger.warning("MAL token invalid error (attempt %d/3).", consecutive_errors)
            update_user_fields(
                canonical_uid,
                set_fields={
                    "mal_consecutive_auth_errors": consecutive_errors,
                    "mal_last_auth_error_at": time.time(),
                    "mal_expires_at": forced_expiry,
                },
            )
    except Exception as e:
        logger.error("Failed to handle invalid MAL token: %s", type(e).__name__)


def _usable_simkl_token(user: dict | None) -> str | None:
    if not user or user.get("simkl_token_expired"):
        return None
    token = user.get("simkl_access_token")
    if token and simkl_version_for_token(token) == "v2":
        expiry = user.get("simkl_expires_at")
        if expiry is None or expiry <= datetime.now(UTC).replace(tzinfo=None):
            return None
    return token


async def get_or_refresh_simkl_token(
    user_id: str, force: bool = False, *, rejected_token: str | None = None
) -> str | None:
    from app.api import simkl as simkl_api

    def usable(user: dict | None) -> str | None:
        token = _usable_simkl_token(user)
        return token if token != rejected_token else None

    def needs_refresh(user: dict) -> bool:
        token = user.get("simkl_access_token")
        if not token or user.get("simkl_token_expired") or simkl_version_for_token(token) != "v2":
            return False
        expiry = user.get("simkl_expires_at")
        return force or expiry is None or expiry <= datetime.now(UTC).replace(tzinfo=None) + timedelta(days=1)

    user = get_user(user_id)
    if not user or not needs_refresh(user):
        return usable(user)

    uid = str(user.get("uid") or user_id)
    original = rejected_token or user["simkl_access_token"]

    def changed(current: dict) -> bool:
        return current.get("simkl_access_token") != original

    async with _simkl_refresh_locks[uid]:
        user = get_user(uid)
        if not user or changed(user) or not needs_refresh(user) or not user.get("simkl_refresh_token"):
            return usable(user)

        try:
            owner = _acquire_refresh_lease(uid, "simkl", fail_closed=True)
        except Exception as error:
            logger.warning("Simkl refresh lease unavailable: %s", type(error).__name__)
            return usable(user)
        if not owner:
            return await _wait_for_other_refresh(uid, "simkl", changed, usable)

        try:
            user = get_user(uid)
            if not user or changed(user) or not needs_refresh(user) or not user.get("simkl_refresh_token"):
                return usable(user)

            refresh_token = user["simkl_refresh_token"]
            condition = {
                "uid": uid,
                "simkl_access_token": original,
                "simkl_refresh_lock_owner": owner,
            }
            try:
                async with asyncio.timeout(10):
                    data = await simkl_api.refresh_access_token(refresh_token)
                fields = simkl_api.v2_token_fields(data, refresh_token=refresh_token)
            except simkl_api.SimklOAuthError as error:
                if error.code != "invalid_grant":
                    return usable(user)
                result = users_collection.update_one(
                    condition,
                    {
                        "$set": {
                            "simkl_enabled": False,
                            "simkl_token_expired": True,
                            "simkl_expired_at": time.time(),
                            "simkl_consecutive_auth_errors": 0,
                        },
                        "$unset": {"simkl_last_auth_error_at": ""},
                    },
                )
                if result.matched_count:
                    invalidate_user_watchlist_cache(uid)
                    return None
                return usable(get_user(uid))
            except Exception as error:
                logger.warning("Simkl refresh temporarily failed: %s", type(error).__name__)
                return usable(user)

            result = users_collection.update_one(condition, {"$set": fields})
            if result.matched_count:
                return fields["simkl_access_token"]
            return usable(get_user(uid))
        finally:
            _release_refresh_lease(uid, "simkl", owner)


def reset_simkl_error_counter(user_id: str):
    """Reset the Simkl consecutive auth error counter to 0 on success."""
    try:
        user = get_user(user_id)
        if user and (user.get("simkl_consecutive_auth_errors", 0) > 0 or "simkl_last_auth_error_at" in user):
            canonical_uid = str(user.get("uid") or user_id)
            update_user_fields(
                canonical_uid,
                set_fields={"simkl_consecutive_auth_errors": 0},
                unset_fields=["simkl_last_auth_error_at"],
            )
            logger.info("Reset Simkl auth error counter")
    except Exception as e:
        logger.error("Failed to reset Simkl error counter: %s", type(e).__name__)


def mark_simkl_reconnect(user_id: str, token: str, reason: str) -> None:
    try:
        user = get_user(user_id)
        if user:
            users_collection.update_one(
                {"uid": str(user.get("uid") or user_id), "simkl_access_token": token},
                {"$set": {"simkl_needs_reconnect": True, "simkl_reconnect_reason": reason}},
            )
    except Exception as error:
        logger.warning("Could not mark Simkl reconnect: %s", type(error).__name__)


def handle_invalid_simkl_token(user_id: str, *, expected_token: str | None = None):
    """Handles an invalid Simkl token (401/403). Tracks consecutive errors and
    marks expired after 3 failures.
    """
    try:
        user = get_user(user_id)
        if not user or not user.get("simkl_access_token"):
            return
        if expected_token is not None and user["simkl_access_token"] != expected_token:
            return

        canonical_uid = str(user.get("uid") or user_id)
        consecutive_errors = user.get("simkl_consecutive_auth_errors", 0) + 1

        if consecutive_errors >= 3:
            logger.warning("Simkl token failed 3 consecutive times. Automatically marking expired")
            fields = {
                "simkl_enabled": False,
                "simkl_consecutive_auth_errors": 0,
                "simkl_token_expired": True,
                "simkl_expired_at": time.time(),
            }
            if expected_token is None:
                update_user_fields(canonical_uid, fields, unset_fields=["simkl_last_auth_error_at"])
            else:
                result = users_collection.update_one(
                    {"uid": canonical_uid, "simkl_access_token": expected_token},
                    {"$set": fields, "$unset": {"simkl_last_auth_error_at": ""}},
                )
                if not result.matched_count:
                    return
            invalidate_user_watchlist_cache(canonical_uid)
        else:
            logger.warning("Simkl token invalid error (attempt %d/3).", consecutive_errors)
            fields = {
                "simkl_consecutive_auth_errors": consecutive_errors,
                "simkl_last_auth_error_at": time.time(),
            }
            if expected_token is None:
                update_user_fields(canonical_uid, fields)
            else:
                users_collection.update_one(
                    {"uid": canonical_uid, "simkl_access_token": expected_token},
                    {"$set": fields},
                )
    except Exception as e:
        logger.error("Failed to handle invalid Simkl token: %s", type(e).__name__)


async def get_or_refresh_kitsu_token(
    user_id: str, force: bool = False, *, rejected_token: str | None = None,
    link_id: str | None = None, rejected_revision: str | None = None,
) -> dict | None:
    """Return a usable grant snapshot for the current link."""
    from app.api import kitsu as kitsu_api

    from .kitsu_grants import (
        claim_kitsu_lease,
        get_kitsu_grant,
        grant_selector,
        grants,
        invalidate_kitsu_cache,
        owns_kitsu_lease,
        release_kitsu_lease,
        token_fields,
    )

    def current_grant() -> dict | None:
        user = get_user(user_id)
        if user and user.get("kitsu_enabled", True) and (link_id is None or user.get("kitsu_link_id") == link_id):
            return get_kitsu_grant(user)
        return None

    def usable(grant: dict | None) -> dict | None:
        if not grant or grant.get("token_expired") or grant["expires_at"] <= datetime.now(UTC).replace(tzinfo=None):
            return None
        if grant["access_token"] == rejected_token and (
            rejected_revision is None or grant["revision"] == rejected_revision
        ):
            return None
        return grant

    original = current_grant()
    if not original or original.get("token_expired"):
        return None
    uid, link_id = original["_id"], original["link_id"]
    if force and rejected_token is not None and usable(original):
        return original
    if not force and original["expires_at"] > datetime.now(UTC).replace(tzinfo=None) + timedelta(days=3):
        return usable(original)

    collection = grants()
    selector = grant_selector(original)
    try:
        owner = _acquire_refresh_lease(uid, "kitsu", fail_closed=True, collection=collection, selector=selector)
    except Exception as error:
        logger.warning("Kitsu refresh lease unavailable: %s", type(error).__name__)
        return usable(original)

    async def wait_for_refresh() -> dict | None:
        deadline = time.monotonic() + _REFRESH_WAIT_SECONDS
        while time.monotonic() < deadline:
            latest = current_grant()
            if not latest or latest.get("revision") != original["revision"] or not latest.get("kitsu_refresh_lock_owner"):
                return usable(latest)
            await asyncio.sleep(0.25)
        return usable(current_grant())

    if not owner:
        return await wait_for_refresh()

    condition = {**selector, "kitsu_refresh_lock_owner": owner}
    digest = original["refresh_token_sha256"]
    shared_lease = f"refresh:{digest}"
    shared_owner = None
    try:
        current = current_grant()
        if not current or current["revision"] != original["revision"]:
            return usable(current)

        # Doorkeeper can issue the same grant to multiple links and invalidates it on rotation.
        # Serialize refresh by digest and advance each still-existing copy with its own CAS.
        shared_owner = claim_kitsu_lease(shared_lease)
        if not shared_owner:
            return await wait_for_refresh()
        siblings = list(collection.find(
            {"_id": {"$ne": uid}, "refresh_token_sha256": digest, "token_expired": {"$ne": True}},
            {"link_id": 1, "revision": 1},
        ))
        try:
            async with asyncio.timeout(10):
                data = await kitsu_api.refresh(original["refresh_token"])
            fields = token_fields(kitsu_api.grant_fields(data, original["refresh_token"]))
        except kitsu_api.KitsuOAuthError as error:
            if error.code == "invalid_grant" and error.status in (400, 401):
                expired = {"token_expired": True, "expired_at": time.time(), "consecutive_auth_errors": 0}
                result = collection.update_one(condition, {"$set": expired, "$unset": {"last_auth_error_at": ""}})
                if result.matched_count:
                    invalidate_kitsu_cache(uid, link_id)
                return usable(current_grant())
            logger.warning("Kitsu refresh temporarily failed: %s", error.code)
            return usable(current_grant())
        except TimeoutError:
            logger.warning("Kitsu refresh timed out")
            return usable(current_grant())

        if not owns_kitsu_lease(shared_lease, shared_owner):
            return usable(current_grant())
        result = collection.update_one(condition, {"$set": fields})
        for sibling in siblings:
            collection.update_one(
                {**grant_selector(sibling), "token_expired": {"$ne": True}}, {"$set": fields},
            )
        if not result.matched_count:
            logger.debug("Kitsu refresh ignored after grant changed")
        return usable(current_grant())
    finally:
        if shared_owner:
            release_kitsu_lease(shared_lease, shared_owner)
        _release_refresh_lease(uid, "kitsu", owner, collection=collection, selector={"_id": uid, "link_id": link_id})
