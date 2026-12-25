"""Let someone pick which account keeps a tracker that is on more than one."""

from datetime import UTC, datetime
from hmac import compare_digest, digest

from quart import flash, redirect, render_template, request, session, url_for

from app.lib.log import get_logger
from app.lib.notices import SIGNIN_CHOICE_EXPIRED
from app.routes.auth.access import session_uid
from app.routes.auth.blueprint import auth_bp
from app.routes.auth.helpers import (
    _PREFIXES,
    CLAIM_SESSION_KEY,
    CLAIMS,
    TRACKER_LABELS,
    TrackerAccountConflict,
    _identity_query,
    finish_tracker_signin,
)
from app.routes.auth.tracker_transfers import (
    TRANSFERS,
    _attach_tracker,
    account_connections,
    complete_transfer,
    ensure_movable,
    identity_keys,
    invalidate_transfer_caches,
    login_works,
    prepare_transfer,
    tracker_identity_key,
    tracker_slots,
    transfer_in_progress,
    transfer_locks,
)
from app.routes.utils import rate_limit
from app.services.db import db
from app.services.db.playback_grants import TRACKER_FIELDS, LinkConflict, identity_digest
from app.services.secret_fields import has_unreadable
from app.services.simkl_auth import schedule_simkl_revocation

logger = get_logger("auth")
_HEADERS = {"Cache-Control": "no-store", "Referrer-Policy": "same-origin"}
_SHOWN = ("number", "created", "deleted", "logins", "removed", "connections", "blocked")
_USERNAMES = {"mal": "name", "anilist": "anilist_username", "simkl": "simkl_username"}


def _selector(browser):
    claim_id, binding = browser.get(CLAIM_SESSION_KEY), browser.get("tracker_attempt_binding")
    if not claim_id or not binding:
        return None
    return {
        "_id": claim_id, "binding": binding, "account_uids": {"$exists": True}, "expires_at": {"$gt": datetime.now(UTC)},
    }


def _pending(browser):
    """The waiting choice without its tokens."""
    selector = _selector(browser)
    return db.get_collection(CLAIMS).find_one(selector, {"fields": 0}) if selector else None


def _csrf(claim, choice):
    return digest(claim["binding"].encode(), f"{claim['_id']}:signin:{choice}".encode(), "sha256").hex()


def _day(value):
    return f"{value.day} {value.strftime('%b %Y')}" if isinstance(value, datetime) else None


def _describe(user, current):
    connected = []
    for provider, identity in tracker_slots(user).items():
        if provider != current and identity:
            name = user.get(_USERNAMES[provider]) if user.get(TRACKER_FIELDS[provider][1]) else "disconnected"
            connected.append(f"{TRACKER_LABELS[provider]} ({name})" if name else TRACKER_LABELS[provider])
    grants = account_connections(user)
    connected.extend(key.capitalize() for key in grants)
    if user.get("kitsu_user_id") and "kitsu" not in grants:
        connected.append("Kitsu (disconnected)")
    synced = max((
        sync["last_ok_at"] for sync in (user.get("last_sync") or {}).values()
        if isinstance(sync, dict) and isinstance(sync.get("last_ok_at"), datetime)
    ), default=None)
    created = user.get("created_at") or getattr(user["_id"], "generation_time", None)
    return {
        "created": _day(created),
        "also": connected,
        "synced": _day(synced),
        "synced_at": synced,
    }


def _accounts(claim):
    """Accounts that still have this tracker, each with its place in the saved list, so the page never shows an ID."""
    users, query = db.get_collection("users"), _identity_query(claim["provider"], claim["tracker_id"])
    accounts = []
    for index, uid in enumerate(claim["account_uids"]):
        if user := users.find_one({**query, "uid": uid}):
            accounts.append({"choice": str(index), "number": index + 1, "csrf": _csrf(claim, index), **_describe(user, claim["provider"])})
    latest = max((row for row in accounts if row["synced_at"]), key=lambda row: row["synced_at"], default=None)
    for row in accounts:
        row["latest"] = row is latest and len(accounts) > 1
    return accounts


def _keep_plan(claim, keep):
    """What keeping one account does to every other account that has this tracker."""
    provider, tracker_id = claim["provider"], claim["tracker_id"]
    found = {user["uid"]: user for user in db.get_collection("users").find(_identity_query(provider, tracker_id))}
    winner = found.get(claim["account_uids"][keep])
    if winner is None or found.keys() - set(claim["account_uids"]):
        raise TrackerAccountConflict()
    rows = [(index, found[uid]) for index, uid in enumerate(claim["account_uids"]) if uid in found]
    slots = tracker_slots(winner)
    keys, state, others = identity_keys(slots) | {tracker_identity_key(provider, tracker_id)}, [], []
    for index, user in rows:
        grants, own = account_connections(user), tracker_slots(user)
        keys |= identity_keys(own)
        state.append([str(user["_id"]), user["uid"], own, grants, user.get("manifest_token")])
        if user is winner:
            continue
        # The same tracker on both accounts goes too, but only while the kept account has a working login for it.
        shared = {
            key: identity for key, identity in own.items()
            if key != provider and identity and slots.get(key) == identity and login_works(winner, key)
            and not _made_with(user, key)
        }
        logins = [TRACKER_LABELS[key] for key, identity in own.items() if key != provider and key not in shared and identity]
        logins.extend(key.capitalize() for key in dict.fromkeys((*grants, "kitsu"))
                      if grants.get(key, (None, False))[1] or (key == "kitsu" and user.get("kitsu_user_id")))
        others.append({
            "number": index + 1, "user": user, "created": _describe(user, provider)["created"], "shared": shared, "deleted": not logins, "logins": logins,
            "removed": [TRACKER_LABELS[key] for key in (provider, *shared)],
            "connections": [key.capitalize() for key in grants],
            # An account named after this tracker can always be opened with it, so it can only stay whole or go.
            "blocked": bool(logins) and _made_with(user, provider),
        })
    return {
        "winner": winner, "others": others, "keys": keys, "slots": slots,
        "confirmation": identity_digest(claim["binding"], keep, state, [
            [row["number"], row["deleted"], row["blocked"], row["shared"], row["logins"]] for row in others
        ]),
    }


def _made_with(user, provider):
    return provider in _PREFIXES and user["uid"].startswith(_PREFIXES[provider])



async def _expired():
    await flash(SIGNIN_CHOICE_EXPIRED, "warning")
    return redirect(url_for("ui.index"), code=303)


@auth_bp.get("/choose-account")
@rate_limit(limit=30, period_seconds=60)
async def signin_account_choice():
    claim = _pending(session)
    accounts = _accounts(claim) if claim else []
    if not accounts:
        return await _expired()
    plan, keep = None, next((row for row in accounts if row["choice"] == request.args.get("keep")), None)
    if keep:
        try:
            plan = _keep_plan(claim, int(keep["choice"]))
        except TrackerAccountConflict:
            return await _expired()
    html = await render_template(
        "signin_choice.html", label=TRACKER_LABELS[claim["provider"]], accounts=accounts,
        cancel_csrf=_csrf(claim, "cancel"), guest=bool(claim.get("guest_uid")), keep=keep,
        others=[{key: row[key] for key in _SHOWN} for row in plan["others"]] if plan else [],
        blocked=bool(plan and any(row["blocked"] for row in plan["others"])),
        confirmation=plan["confirmation"] if plan else None,
    )
    return html, 200, _HEADERS


def _keep_account(claim, keep, confirmation):
    """Give the tracker to the kept account and take it from the others. Interrupted work is finished later."""
    provider = claim["provider"]
    plan = _keep_plan(claim, keep)
    uids = [plan["winner"]["uid"], *(row["user"]["uid"] for row in plan["others"])]
    with transfer_locks(plan["keys"], uids, uids[1:]):
        latest = _keep_plan(claim, keep)
        if (
            not latest["keys"] <= plan["keys"] or not compare_digest(confirmation, latest["confirmation"])
            or any(row["blocked"] for row in latest["others"])
        ):
            raise TrackerAccountConflict()
        if transfer_in_progress(*uids):
            raise LinkConflict()
        winner, others = latest["winner"], latest["others"]
        ensure_movable(winner, (provider,))
        for row in others:
            ensure_movable(row["user"], tracker_slots(row["user"]) if row["deleted"] else (provider, *row["shared"]))
        claims, selector = db.get_collection(CLAIMS), _selector(session)
        # Never remove an account for a login that can't be read.
        if has_unreadable(claims.find_one(selector)):
            raise TrackerAccountConflict()
        saved = claims.find_one_and_delete(selector)
        if saved is None:
            raise TrackerAccountConflict()
        if not others:
            previous_refresh = winner.get("simkl_refresh_token") if provider == "simkl" else None
            winner = _attach_tracker(winner, provider, saved["fields"], moving=False)
            if previous_refresh != winner.get("simkl_refresh_token"):
                schedule_simkl_revocation(previous_refresh)
            invalidate_transfer_caches(winner)
        # Several accounts: every step is saved at once before the first change, so none can get lost.
        jobs = [prepare_transfer(
            saved, winner, row["user"], "keep" if row["deleted"] else "move", {}, latest["keys"],
            shared=row["shared"], step=(position, len(others)) if len(others) > 1 else None,
        ) for position, row in enumerate(others, 1)]
        if len(jobs) > 1:
            db.get_collection(TRANSFERS).insert_many(jobs)
        for job in jobs:
            winner = complete_transfer(job)
        guest_uid = claim.get("guest_uid")
        if guest_uid and session_uid(session) == guest_uid:
            db.get_collection("users").delete_one({"uid": guest_uid, "is_guest": True})
        finish_tracker_signin(session, winner["uid"], provider, claim["tracker_id"])
        return saved["fields"], any(row["deleted"] for row in others)


@auth_bp.post("/choose-account")
@rate_limit(limit=10, period_seconds=60)
async def keep_signin_account():
    form = await request.form
    choice, supplied, confirmation = (form.get(key, "") for key in ("choice", "csrf_token", "confirmation"))
    claim = _pending(session)
    if claim is None:
        return await _expired()
    if not (supplied + confirmation).isascii() or not compare_digest(supplied, _csrf(claim, choice)):
        return "Sign in again.", 403, _HEADERS

    selector = _selector(session)
    if choice == "cancel":
        db.get_collection(CLAIMS).delete_one(selector)
        session.pop(CLAIM_SESSION_KEY, None)
        return redirect(url_for("ui.index"), code=303)

    try:
        fields, deleted = _keep_account(claim, int(choice), confirmation)
    except LinkConflict:
        await flash("Try again in a moment.", "warning")
        return redirect(url_for("auth.signin_account_choice"), code=303)
    except TrackerAccountConflict:
        db.get_collection(CLAIMS).delete_one(selector)
        session.pop(CLAIM_SESSION_KEY, None)
        return await _expired()
    except Exception as error:
        logger.error("Keeping the chosen account failed: %s", type(error).__name__)
        db.get_collection(CLAIMS).delete_one(selector)
        session.pop(CLAIM_SESSION_KEY, None)
        await flash("Could not finish. Sign in again to complete it.", "danger")
        return redirect(url_for("ui.index"), code=303)

    label = TRACKER_LABELS[claim["provider"]]
    if fields.get("simkl_needs_reconnect"):
        await flash("Simkl connected with read-only access. Reconnect to enable progress sync.", "warning")
    else:
        await flash(f"Signed in. {label} is now only on this account.", "success")
    if deleted:
        await flash("If your app used the deleted account, reinstall AniSync from here.", "info")
    return redirect(url_for("ui.configure", _anchor="install" if deleted else "accounts"), code=303)
