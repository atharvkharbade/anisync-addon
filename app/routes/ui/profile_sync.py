from datetime import UTC, datetime

from app.lib.log import get_logger
from app.services.db import get_user, is_anilist_in_cooldown, reset_anilist_error_counter, update_user_fields
from app.services.db.users import observed_user_fields
from app.services.simkl_auth import call_with_simkl_token

logger = get_logger("auth")


async def _refresh_playback_profile_names(uid: str) -> bool:
    """Update the stored Stremio/Nuvio profile names, read-only on the provider side. Returns True if any were checked."""
    import asyncio

    from app.api import nuvio, stremio
    from app.services import nuvio_user_auth
    from app.services.db.playback_grants import grants, selector
    from app.services.stremio_credentials import key_filter, stremio_key

    checked = False
    stremio_grant = grants("stremio").find_one({"_id": uid, "expired": {"$ne": True}})
    if stremio_grant and stremio_grant.get("link_id"):
        try:
            async with asyncio.timeout(10):
                profiles = stremio.profiles(await stremio.get_user(stremio_key(stremio_grant)))
            wanted = stremio_grant.get("profile_id")
            match = next((p for p in profiles if (p.id == wanted if wanted else p.primary)), None)
            checked = True
            if match and match.name != stremio_grant.get("profile_name"):
                grants("stremio").update_one(
                    {**selector(stremio_grant), **key_filter(stremio_grant)},
                    {"$set": {"profile_name": match.name}},
                )
        except Exception as error:
            logger.debug("Stremio profile name refresh skipped: %s", type(error).__name__)

    nuvio_grant = grants("nuvio").find_one({"_id": uid, "expired": {"$ne": True}})
    if nuvio_grant and nuvio_grant.get("account_id") and nuvio_grant.get("link_id"):
        try:
            async with asyncio.timeout(24):
                profiles = await nuvio_user_auth.with_access(
                    nuvio_grant, lambda token: nuvio.profiles(token, nuvio_grant["account_id"]),
                )
            index, wanted = nuvio_grant.get("profile_index"), nuvio_grant.get("profile_id")
            match = next((p for p in profiles if p.index == index
                          and (p.id == wanted or wanted == nuvio.DEFAULT_PROFILE_ID)), None)
            checked = True
            if match and match.name != nuvio_grant.get("profile_name"):
                grants("nuvio").update_one(
                    {**selector(nuvio_grant), "profile_index": index}, {"$set": {"profile_name": match.name}},
                )
        except Exception as error:
            logger.debug("Nuvio profile name refresh skipped: %s", type(error).__name__)
    return checked


async def sync_user_profiles_task(user_id: str):
    from app.api import anilist as al_api
    from app.api import mal as mal_api

    user = get_user(user_id)
    if not user:
        return

    now = datetime.now(UTC).replace(tzinfo=None)
    profile_fields = {}
    credentials = {}

    # 1. Sync MAL profile details if connected and enabled
    if user.get("mal_access_token") and user.get("mal_enabled", True):
        expiry = user.get("mal_expires_at")
        if expiry and now > expiry:
            logger.warning("Skipping MAL profile sync - token expired")
        else:
            try:
                user_info = await mal_api.get_user_details(user["mal_access_token"])
                if user_info.get("name"):
                    profile_fields["name"] = user_info["name"]
                if user_info.get("picture"):
                    profile_fields["mal_picture"] = user_info["picture"]
                    profile_fields["picture"] = user_info["picture"]
                credentials["mal_access_token"] = user["mal_access_token"]
            except Exception as e:
                logger.error("Failed to sync MAL profile in background: %s", type(e).__name__)

    # 2. Sync AniList profile details if connected and enabled
    if user.get("anilist_token") and user.get("anilist_enabled", True) and not is_anilist_in_cooldown(user):
        try:
            viewer = await al_api.get_viewer(user["anilist_token"])
            if viewer.get("id"):
                reset_anilist_error_counter(user_id, expected_token=user["anilist_token"])
            if viewer.get("name"):
                profile_fields["anilist_username"] = viewer["name"]
            if viewer.get("avatar", {}).get("large"):
                profile_fields["anilist_picture"] = viewer["avatar"]["large"]
                if not (profile_fields.get("mal_picture") or user.get("mal_picture")):
                    profile_fields["picture"] = viewer["avatar"]["large"]
            credentials["anilist_token"] = user["anilist_token"]
        except Exception as e:
            logger.error("Failed to sync AniList profile in background: %s", type(e).__name__)

    # 3. Sync Simkl profile details if connected and enabled
    if user.get("simkl_access_token") and user.get("simkl_enabled", True):
        from app.api import simkl as simkl_api

        async def fetch_simkl_profile(token):
            result = await simkl_api.get_user_details(token)
            credentials["simkl_access_token"] = token
            return result

        try:
            user_info = await call_with_simkl_token(
                user_id, fetch_simkl_profile, count_strikes=False, token_hint=user["simkl_access_token"]
            )
            simkl_username = user_info.get("user", {}).get("name")
            simkl_avatar = user_info.get("user", {}).get("avatar")
            if simkl_username:
                profile_fields["simkl_username"] = simkl_username
            if simkl_avatar:
                profile_fields["simkl_avatar"] = simkl_avatar
                if not any(profile_fields.get(field) or user.get(field) for field in ("mal_picture", "anilist_picture")):
                    profile_fields["picture"] = simkl_avatar
        except Exception as e:
            logger.error("Failed to sync Simkl profile in background: %s", type(e).__name__)

    if user.get("kitsu_link_id") and user.get("kitsu_enabled", True):
        from app.api import kitsu as kitsu_api
        from app.services.db import users_collection
        from app.services.kitsu_user_auth import call_with_kitsu_token

        try:
            profile = await call_with_kitsu_token(
                user_id, kitsu_api.get_self, link_id=user["kitsu_link_id"], count_strikes=False,
            )
            if profile["id"] == user.get("kitsu_user_id"):
                result = users_collection.update_one(
                    {"uid": user["uid"], "kitsu_link_id": user["kitsu_link_id"]},
                    {"$set": {"kitsu_username": profile["username"], "kitsu_avatar": profile["avatar"],
                              "last_profile_sync": now}},
                )
                if not result.matched_count:
                    logger.debug("Kitsu profile sync ignored after link changed")
        except Exception as error:
            logger.debug("Kitsu profile sync skipped: %s", type(error).__name__)

    playback_checked = await _refresh_playback_profile_names(str(user.get("uid") or user_id))

    if not credentials and playback_checked:
        # Accounts with only Stremio/Nuvio linked still need the weekly gate, or every configure load re-checks.
        update_user_fields(user.get("uid") or user_id, {"last_profile_sync": now})
    if credentials:
        profile_fields["last_profile_sync"] = now
        if "picture" in profile_fields:
            credentials.update(observed_user_fields(user, ("picture", "mal_picture", "anilist_picture")))
        if "_id" in user:
            credentials["_id"] = user["_id"]
        update_user_fields(user.get("uid") or user_id, profile_fields, expected=credentials)
