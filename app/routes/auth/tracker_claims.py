"""Browser confirmation for a verified tracker link collision."""

from datetime import UTC, datetime
from hmac import compare_digest, digest

from quart import flash, redirect, request, session, url_for

from app.lib.log import get_logger
from app.lib.notices import TRACKER_ACCOUNT_CONFLICT
from app.routes.auth.access import owning_user
from app.routes.auth.blueprint import auth_bp
from app.routes.auth.helpers import (
    CLAIM_SESSION_KEY,
    CLAIMS,
    TRACKER_LABELS,
    TrackerAccountConflict,
    _identity_query,
    apply_verified_tracker,
    finish_tracker_signin,
    save_tracker_connection,
    tracker_credentials_digest,
)
from app.routes.auth.tracker_transfers import (
    account_connections,
    complete_transfer,
    ensure_movable,
    identity_keys,
    invalidate_transfer_caches,
    prepare_transfer,
    tracker_identity_key,
    tracker_slots,
    transfer_in_progress,
    transfer_locks,
)
from app.routes.utils import rate_limit
from app.services.db import db
from app.services.db.playback_grants import LinkConflict, identity_digest, remember_tracker_authority
from app.services.simkl_auth import schedule_simkl_revocation

logger = get_logger("auth")
ACTIONS = ("switch", "delete-current", "keep", "cancel")


def _claim_selector(browser, uid, claim_id):
    binding = browser.get("tracker_attempt_binding")
    if not binding or not claim_id or claim_id != browser.get(CLAIM_SESSION_KEY):
        return None
    return {"_id": claim_id, "binding": binding, "current_uid": uid, "expires_at": {"$gt": datetime.now(UTC)}}


def _accounts(claim, current):
    provider, identity = claim["provider"], claim["tracker_id"]
    users = db.get_collection("users")
    if current["_id"] != claim["current_document"]:
        raise TrackerAccountConflict()
    matches = list(users.find(_identity_query(provider, identity)).limit(2))
    if len(matches) != 1 or matches[0]["_id"] != claim["old_document"] or matches[0]["uid"] != claim["old_uid"]:
        raise TrackerAccountConflict()
    if tracker_credentials_digest(provider, matches[0]) != claim["old_credentials"]:
        raise TrackerAccountConflict()
    return matches[0]


def _csrf(browser, claim_id, action):
    message = f"{claim_id}:{action}".encode()
    return digest(browser["tracker_attempt_binding"].encode(), message, "sha256").hex()


def _plan(claim, other, current, browser):
    provider = claim["provider"]
    other_slots, current_slots = tracker_slots(other), tracker_slots(current)
    other_grants, current_grants = account_connections(other), account_connections(current)
    other_logins = [TRACKER_LABELS[key] for key in other_slots if key != provider]
    other_logins.extend(key.capitalize() for key, (_, login) in other_grants.items() if login)
    moves = {
        key: identity for key, identity in current_slots.items()
        if key != provider and key not in other_slots and identity
    }
    dropped = [
        TRACKER_LABELS[key] for key, identity in current_slots.items()
        if key not in moves and (key != provider or identity != claim["tracker_id"])
    ]
    keys = identity_keys(other_slots) | identity_keys(current_slots) | {
        tracker_identity_key(provider, claim["tracker_id"]),
    }
    snapshot = identity_digest(
        other_slots, current_slots, other_grants, current_grants, other.get("manifest_token"), current.get("manifest_token"),
    )
    return {
        "id": claim["_id"], "label": TRACKER_LABELS[provider], "other_logins": other_logins,
        "move_labels": [TRACKER_LABELS[key] for key in moves], "dropped": dropped,
        "current_connections": [key.capitalize() for key in current_grants],
        "other_connections": [key.capitalize() for key in other_grants],
        "replaces_current_tracker": provider in current_slots and current_slots[provider] != claim["tracker_id"],
        "moves": moves, "keys": keys,
        "confirmation": identity_digest(browser["tracker_attempt_binding"], snapshot),
        "csrf": {action: _csrf(browser, claim["_id"], action) for action in ACTIONS},
    }


def pending_tracker_claim(browser, user):
    claim_id = browser.get(CLAIM_SESSION_KEY)
    if not claim_id or user.get("is_guest"):
        return None
    selector = _claim_selector(browser, user["uid"], claim_id)
    if selector is None:
        return None
    try:
        claim = db.get_collection(CLAIMS).find_one(selector, {"fields": 0})
        if claim:
            return _plan(claim, _accounts(claim, user), user, browser)
    except TrackerAccountConflict:
        return None
    except Exception as error:
        logger.warning("Could not read tracker account choice: %s", type(error).__name__)
    return None


def _switch_to_other(claim, other):
    provider, tracker_id = claim["provider"], claim["tracker_id"]
    updated = other.copy()
    previous_refresh = apply_verified_tracker(updated, provider, claim["fields"], preserve_preferences=True)
    if not save_tracker_connection(provider, other, updated):
        raise TrackerAccountConflict()
    remember_tracker_authority(updated["uid"], updated, trusted_link=(provider, tracker_id))
    if previous_refresh != updated.get("simkl_refresh_token"):
        schedule_simkl_revocation(previous_refresh)
    return updated


@auth_bp.post("/tracker-account-choice")
@rate_limit(limit=10, period_seconds=60)
async def tracker_account_choice():
    owner = owning_user(session)
    if not owner:
        return "Sign in to open these settings.", 403, {"Cache-Control": "no-store"}
    form = await request.form
    action, supplied = form.get("choice", ""), form.get("csrf_token", "")
    selector = _claim_selector(session, owner["uid"], form.get("claim_id"))
    accounts_url = url_for("ui.configure", _anchor="accounts")
    if selector is None:
        return "Open Accounts and try again.", 403, {"Cache-Control": "no-store"}
    if action not in ACTIONS or not supplied.isascii() or not compare_digest(
        supplied, _csrf(session, selector["_id"], action),
    ):
        return "Open Accounts and try again.", 403, {"Cache-Control": "no-store"}

    claims = db.get_collection(CLAIMS)
    try:
        claim = claims.find_one(selector, {"fields": 0})
        if claim is None:
            raise TrackerAccountConflict()
        if action == "cancel":
            claims.find_one_and_delete({**selector, "expires_at": {"$gt": datetime.now(UTC)}})
            session.pop(CLAIM_SESSION_KEY, None)
            return redirect(accounts_url, code=303)
        other = _accounts(claim, owner)
        plan = _plan(claim, other, owner, session)
        loser_uid = {"keep": other["uid"], "delete-current": owner["uid"]}.get(action)
        with transfer_locks(plan["keys"], (owner["uid"], other["uid"]), loser_uid):
            current = owning_user(session)
            if not current or current["uid"] != owner["uid"]:
                return "Sign in to open these settings.", 403, {"Cache-Control": "no-store"}
            other = _accounts(claim, current)
            latest = _plan(claim, other, current, session)
            if (
                not latest["keys"] <= plan["keys"]
                or loser_uid and form.get("confirmation") != latest["confirmation"]
                or action == "keep" and latest["other_logins"]
            ):
                raise TrackerAccountConflict()
            if transfer_in_progress(current["uid"], other["uid"]):
                raise LinkConflict()
            ensure_movable(other, (claim["provider"],))
            if action == "keep":
                ensure_movable(current, (claim["provider"],))
            if action == "delete-current":
                ensure_movable(current, latest["moves"])
            claim = claims.find_one_and_delete({**selector, "expires_at": {"$gt": datetime.now(UTC)}})
            if claim is None:
                raise TrackerAccountConflict()
            session.pop(CLAIM_SESSION_KEY, None)
            if action == "keep":
                job = prepare_transfer(claim, current, other, action, {}, latest["keys"])
                winner = complete_transfer(job)
            else:
                winner = _switch_to_other(claim, other)
                if action == "delete-current":
                    job = prepare_transfer(claim, winner, current, action, latest["moves"], latest["keys"])
                    winner = complete_transfer(job)
                else:
                    invalidate_transfer_caches(winner)

        finish_tracker_signin(session, winner["uid"], claim["provider"], claim["tracker_id"])
        await flash("Reinstall AniSync from here so your app uses these settings.", "info")
        return redirect(url_for("ui.configure", _anchor="install"), code=303)
    except LinkConflict:
        await flash("Try again in a moment.", "warning")
    except TrackerAccountConflict:
        claims.find_one_and_delete(selector)
        session.pop(CLAIM_SESSION_KEY, None)
        await flash(TRACKER_ACCOUNT_CONFLICT, "warning")
    except Exception as error:
        logger.warning("Tracker account choice interrupted: %s", type(error).__name__)
        await flash("Could not finish. Sign in with your tracker to open settings again.", "warning")
    return redirect(accounts_url, code=303)
