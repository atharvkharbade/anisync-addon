"""Automatic renewal for Stremio grants stored with encrypted credentials."""
from app.api import stremio
from app.lib.log import get_logger
from app.services.crypto import decrypt_credential
from app.services.db.playback_grants import grants

logger = get_logger("auth")


class RenewalUnavailable(Exception):
    """Transient network or server error preventing Stremio session renewal."""


def stored_profile_pin(grant: dict) -> str:
    """The profile PIN is stored encrypted; older grants may still hold it in plain text."""
    encrypted = grant.get("encrypted_profile_pin")
    if encrypted:
        return decrypt_credential(encrypted)
    pin = grant.get("profile_pin")
    return pin if isinstance(pin, str) else ""


async def renew_stremio_session(grant: dict) -> str | None:
    """
    If the grant has an email and encrypted password, re-authenticate with Stremio, verify the new key
    belongs to the same account and profile, save it and return it. Returns None otherwise.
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
        if profile_id:
            # A failed profile login must stop here: falling back to the account key would act on the
            # primary profile's library under this profile's grant.
            new_key = await stremio.authenticate_profile(new_key, profile_id, pin=stored_profile_pin(grant))
        account_id, renewed_profile = stremio.account_identity(await stremio.get_user(new_key))
        if account_id != grant.get("account_id") or renewed_profile != (profile_id or None):
            logger.warning("Stremio renewal returned a different account or profile; not saved")
            return None

        updated = grants("stremio").update_one(
            {"_id": grant["_id"], "link_id": grant["link_id"]},
            {"$set": {"auth_key": new_key, "expired": False}, "$unset": {"expired_at": ""}},
        )
        if not updated.matched_count:
            return None
        logger.info("Renewed a Stremio session")
        grant["auth_key"] = new_key
        grant["expired"] = False
        return new_key
    except stremio.SignInRejected as err:
        logger.warning("Stremio session renewal rejected: %s", type(err).__name__)
        return None
    except Exception as err:
        logger.warning("Stremio session renewal unavailable: %s", type(err).__name__)
        raise RenewalUnavailable(type(err).__name__) from err
