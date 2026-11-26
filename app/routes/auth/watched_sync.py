"""Configure watched sync on the connected playback grant."""

from quart import session

from app.routes.auth.blueprint import auth_bp
from app.routes.auth.playback import PROOF, connect_error, payload, response, target_uid
from app.services import watched_push
from app.services.db.playback_grants import PROVIDERS, LinkConflict, account_lock, exact_user, grants, owns_account


async def _configure(*, resync: bool):
    try:
        data = await payload()
        uid = target_uid()
        provider = data.get("provider")
        enabled = data.get("enabled")
        if not uid:
            return response(403)
        if provider not in PROVIDERS or (not resync and type(enabled) is not bool):
            return response(400)
        if (resync or enabled) and not watched_push.available(provider):
            return {"ok": False, "error": "Watched sync is currently unavailable for this provider."}, 503, {
                "Cache-Control": "no-store",
            }
        with account_lock(uid):
            user = exact_user(uid)
            grant = grants(provider).find_one({"_id": uid})
            if not user or not grant:
                raise LinkConflict()
            if grant.get("login_enabled") and not owns_account(user, session.get(PROOF)):
                return response(403)
            if grant.get("expired") and (resync or enabled):
                raise LinkConflict()
            if resync:
                if grant.get("watched_sync_enabled") is not True:
                    raise LinkConflict()
                if not watched_push.request_full(provider, grant):
                    return {"ok": False, "error": "Wait 10 minutes between re-sync requests."}, 429, {
                        "Cache-Control": "no-store",
                    }
                queued = True
            else:
                queued = watched_push.set_preference(provider, grant, enabled)
        if queued:
            watched_push.start_requested(uid, provider)
        return response(ok=True, queued=queued)
    except Exception as error:
        return connect_error(error)


@auth_bp.post("/watched-sync/preference")
async def watched_sync_preference():
    return await _configure(resync=False)


@auth_bp.post("/watched-sync/resync")
async def watched_sync_resync():
    return await _configure(resync=True)
