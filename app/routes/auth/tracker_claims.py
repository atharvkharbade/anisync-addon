"""Browser confirmation for a verified tracker link collision."""

from datetime import UTC, datetime
from hmac import compare_digest, digest

from quart import flash, redirect, request, session, url_for

from app.lib.log import get_logger
from app.lib.notices import TRACKER_ACCOUNT_CONFLICT
from app.routes.auth.access import owning_user
from app.routes.auth.blueprint import auth_bp
from app.routes.auth.helpers import (
    CLAIM_LABELS,
    CLAIM_SESSION_KEY,
    CLAIMS,
    TRACKER_LABELS,
    TrackerAccountConflict,
    _identity_query,
    apply_verified_tracker,
    finish_tracker_signin,
    forget_deleted_account,
    made_with,
    save_tracker_connection,
    tracker_credentials_digest,
)
from app.routes.auth.playback import finish_signin, refresh_recommendations
from app.routes.auth.tracker_transfers import (
    _move_fields,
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
from app.services.db.kitsu_grants import _link_kitsu, get_kitsu_grant
from app.services.db.playback_grants import (
    PROVIDERS,
    TRACKER_FIELDS,
    LinkConflict,
    bind,
    exact_user,
    grants,
    identity_digest,
    remember_tracker_authority,
)
from app.services.secret_fields import has_unreadable
from app.services.simkl_auth import schedule_simkl_revocation
from app.services.stremio_catalog_push import request_push

logger = get_logger("auth")
ACTIONS = ("switch", "delete-current", "keep", "move", "cancel")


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
    if provider in TRACKER_FIELDS:
        matches = list(users.find(_identity_query(provider, identity)).limit(2))
    elif provider == "kitsu":
        matches = list(users.find({"kitsu_user_id": identity, "is_guest": {"$ne": True}}).limit(2))
    elif provider in PROVIDERS:
        grant = grants(provider).find_one({"identity": identity, "login_enabled": True}, {"_id": 1})
        doc = users.find_one({"uid": grant["_id"], "is_guest": {"$ne": True}}) if grant else None
        matches = [doc] if doc else []
    else:
        raise TrackerAccountConflict()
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
    other_logins.extend(key.capitalize() for key, (_, login) in other_grants.items() if login and key != provider)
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
    if provider in TRACKER_FIELDS:
        replaces_current = provider in current_slots and current_slots[provider] != claim["tracker_id"]
    elif provider == "kitsu":
        replaces_current = "kitsu" in current_grants and str(current.get("kitsu_user_id") or "") != claim["tracker_id"]
    elif provider in PROVIDERS:
        cur_grant = grants(provider).find_one({"_id": current["uid"]}, {"identity": 1})
        replaces_current = bool(cur_grant and cur_grant.get("identity") != claim["tracker_id"])
    else:
        replaces_current = False
    can_move = bool(other_logins) and not made_with(other, provider)
    return {
        "id": claim["_id"], "label": CLAIM_LABELS[provider], "other_logins": other_logins, "can_move": can_move,
        "move_labels": [TRACKER_LABELS[key] for key in moves], "dropped": dropped,
        "current_connections": [key.capitalize() for key in current_grants],
        "other_connections": [key.capitalize() for key in other_grants if key != provider],
        "replaces_current_tracker": replaces_current,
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
    if provider == "kitsu":
        payload = claim["fields"]
        if not _link_kitsu(other, payload["profile"], payload["fields"], get_kitsu_grant(other)):
            raise TrackerAccountConflict()
        return exact_user(other["uid"]) or other
    if provider in PROVIDERS:
        bind(provider, tracker_id, claim["fields"], None, None, expected_signin_uid=other["uid"], locked=True)
        return exact_user(other["uid"]) or other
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
        loser_uid = {"keep": other["uid"], "move": other["uid"], "delete-current": owner["uid"]}.get(action)
        kitsu_targets = (
            (owner["uid"], other["uid"])
            if claim["provider"] == "kitsu" and action in ("switch", "keep", "move", "delete-current")
            else loser_uid
        )
        with transfer_locks(plan["keys"], (owner["uid"], other["uid"]), kitsu_targets):
            current = owning_user(session)
            if not current or current["uid"] != owner["uid"]:
                return "Sign in to open these settings.", 403, {"Cache-Control": "no-store"}
            other = _accounts(claim, current)
            latest = _plan(claim, other, current, session)
            if (
                not latest["keys"] <= plan["keys"]
                or loser_uid and form.get("confirmation") != latest["confirmation"]
                or action == "keep" and latest["other_logins"]
                or action == "move" and not latest["can_move"]
            ):
                raise TrackerAccountConflict()
            if transfer_in_progress(current["uid"], other["uid"]):
                raise LinkConflict()
            ensure_movable(other, (claim["provider"],))
            if action in ("keep", "move"):
                ensure_movable(current, (claim["provider"],))
            if action == "delete-current":
                ensure_movable(current, latest["moves"])
            # Never replace a working login with one that can't be read, or start a move that can't finish.
            if has_unreadable(claims.find_one(selector)) or action == "delete-current" and any(
                has_unreadable(_move_fields(current, tracker, identity)) for tracker, identity in latest["moves"].items()
            ):
                raise TrackerAccountConflict()
            claim = claims.find_one_and_delete({**selector, "expires_at": {"$gt": datetime.now(UTC)}})
            if claim is None:
                raise TrackerAccountConflict()
            session.pop(CLAIM_SESSION_KEY, None)
            if action in ("keep", "move"):
                job = prepare_transfer(claim, current, other, action, {}, latest["keys"])
                winner = complete_transfer(job)
            else:
                winner = _switch_to_other(claim, other)
                if action == "delete-current":
                    job = prepare_transfer(claim, winner, current, action, latest["moves"], latest["keys"])
                    winner = complete_transfer(job)
                else:
                    invalidate_transfer_caches(winner)

        if claim["provider"] in PROVIDERS:
            finish_signin(claim["provider"], claim["tracker_id"], winner["uid"], False, True)
            if claim["provider"] == "stremio":
                request_push(winner["uid"])
            refresh_recommendations(winner["uid"])
            if action == "move":
                refresh_recommendations(other["uid"])
            if binding := session.pop("stremio_attempt_binding", None):
                db.get_collection("stremio_signin_attempts").delete_many({"binding": binding})
        else:
            finish_tracker_signin(session, winner["uid"], claim["provider"], claim["tracker_id"])
        if action == "move":
            await flash(f"Moved {CLAIM_LABELS[claim['provider']]} to this account.", "success")
            return redirect(accounts_url, code=303)
        await flash("Reinstall AniSync from here so your app uses these settings.", "info")
        return redirect(url_for("ui.configure", _anchor="install"), code=303)
    except LinkConflict:
        await flash("Try again in a moment.", "warning")
    except TrackerAccountConflict:
        claims.find_one_and_delete(selector)
        session.pop(CLAIM_SESSION_KEY, None)
        forget_deleted_account(session)
        await flash(TRACKER_ACCOUNT_CONFLICT, "warning")
    except Exception as error:
        logger.warning("Tracker account choice interrupted: %s", type(error).__name__)
        forget_deleted_account(session)
        await flash("Could not finish. Sign in with your tracker to open settings again.", "warning")
    return redirect(accounts_url, code=303)
