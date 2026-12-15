"""Linked Stremio/Nuvio addon order: read it, and move AniSync to the top."""
import asyncio

from app.api import nuvio
from app.lib.log import get_logger
from app.services import addon_order, nuvio_user_auth
from app.services.db.playback_grants import LinkConflict, exact_user, grants, identity_digest
from app.services.db.write_leases import claim_write_lease, release_write_lease

from .blueprint import auth_bp
from .playback import connect_error, limit_attempt, payload, response, target_uid

logger = get_logger("auth")


@auth_bp.post("/addon-order/status")
async def addon_order_status():
    try:
        await payload()
        uid = target_uid()
        user = exact_user(uid) if uid else None
        if not user:
            return response(403)
        if not limit_attempt("addon-order-status"):
            return response(429)
        result = await addon_order.status(
            user, grants("stremio").find_one({"_id": uid}), grants("nuvio").find_one({"_id": uid}),
        )
        return response(ok=True, **result)
    except Exception as error:
        return connect_error(error)


async def _move_nuvio(token: str, grant: dict, user: dict, above: str) -> str:
    profile, inherits_primary = await addon_order.nuvio_effective_profile(token, grant)
    if inherits_primary:
        return "primary_shared"
    lease_key = f"nuvio-install:{identity_digest(grant['issuer'], grant['account_id'], profile.index)}"
    owner = claim_write_lease(lease_key, duration=35)
    if not owner:
        raise LinkConflict()
    try:
        async with asyncio.timeout(23):
            return await addon_order.nuvio_move(token, grant, user, above, profile_index=profile.index)
    finally:
        try:
            release_write_lease(lease_key, owner)
        except Exception as error:
            logger.warning("Nuvio order lease release failed: %s", type(error).__name__)


@auth_bp.post("/addon-order/move")
async def addon_order_move():
    """Moves AniSync just above the first addon that takes over its shows."""
    try:
        data = await payload()
        app, above = data.get("app"), data.get("above")
        if app not in ("stremio", "nuvio"):
            return response(400)
        # Nuvio stores only URLs and the browser read the manifests, so it says which row to go above.
        if app == "nuvio" and (not isinstance(above, str) or not 0 < len(above) <= 2048):
            return response(400)
        uid = target_uid()
        user = exact_user(uid) if uid else None
        if not user:
            return response(403)
        if not limit_attempt("addon-order-top"):
            return response(429)
        grant = grants(app).find_one({"_id": uid})
        if not grant or grant.get("expired"):
            return response(409)
        if app == "stremio":
            # Shares the install lease, so a move never interleaves with an install or catalog push.
            lease_key = f"stremio-push:{uid}"
            owner = claim_write_lease(lease_key, duration=35)
            if not owner:
                return response(409)
            try:
                async with asyncio.timeout(23):
                    result = await addon_order.stremio_move(grant, addon_order.stremio_is_mine(user))
            finally:
                try:
                    release_write_lease(lease_key, owner)
                except Exception as error:
                    logger.warning("Stremio order lease release failed: %s", type(error).__name__)
        else:
            try:
                result = await nuvio_user_auth.with_access(
                    grant, lambda token: _move_nuvio(token, grant, user, above),
                )
            except (nuvio.InvalidSession, nuvio.ProfileUnavailable):
                result = "expired"
        return response(ok=result in ("moved", "already_fine"), result=result)
    except Exception as error:
        return connect_error(error)

