"""Automatic renewal for Stremio grants stored with encrypted credentials."""
from app.api import stremio
from app.lib.log import get_logger
from app.services.crypto import decrypt_credential
from app.services.db.playback_grants import grants

logger = get_logger("auth")


async def renew_stremio_session(grant: dict) -> str | None:
    """
    If the grant has an email and encrypted password, decrypt and re-authenticate with Stremio.
    Updates the grant in the database with the fresh auth_key and returns it.
    Returns None if renewal is not configured, or if authentication fails.
    """
    if not isinstance(grant, dict):
        return None

    email = grant.get("email")
    enc_password = grant.get("encrypted_password")
    if not email or not enc_password:
        return None

    raw_password = decrypt_credential(enc_password)
    if not raw_password:
        return None

    try:
        new_key = await stremio.login(email, raw_password)
        profile_id = grant.get("profile_id")
        profile_pin = grant.get("profile_pin") or ""
        if profile_id:
            try:
                new_key = await stremio.authenticate_profile(new_key, profile_id, pin=profile_pin)
            except Exception as pin_err:
                logger.warning(f"Profile re-authentication during renewal failed: {pin_err}")

        # Update grant in database with new active key and clear expired flag
        grants("stremio").update_one(
            {"_id": grant["_id"], "link_id": grant["link_id"]},
            {"$set": {"auth_key": new_key, "expired": False}, "$unset": {"expired_at": ""}},
        )
        logger.info(f"Successfully renewed Stremio session token for user {grant.get('_id')}")
        grant["auth_key"] = new_key
        grant["expired"] = False
        return new_key
    except Exception as err:
        logger.warning(f"Stremio session auto-renewal failed for user {grant.get('_id')}: {err}")
        return None
