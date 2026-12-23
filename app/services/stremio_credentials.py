"""How a Stremio login is stored: the session key, email and profile PIN are encrypted, never plain text."""
from app.api.stremio import StremioError
from app.lib.log import get_logger
from app.services.crypto import decrypt_credential, encrypt_credential

logger = get_logger("auth")

# Plain field used before v2.0.5 -> encrypted field that replaces it.
SEALED_FIELDS = {
    "auth_key": "encrypted_auth_key",
    "email": "encrypted_email",
    "profile_pin": "encrypted_profile_pin",
}


class CredentialUnreadable(StremioError):
    """The stored key can't be decrypted, usually because SECRET_KEY changed.

    Deliberately not InvalidKey: Stremio didn't reject anything, so the link must not be marked expired.
    """


def seal(fields: dict) -> dict:
    """The same fields with every plain credential replaced by its encrypted form."""
    sealed = {name: value for name, value in fields.items() if name not in SEALED_FIELDS}
    for plain, encrypted in SEALED_FIELDS.items():
        value = fields.get(plain)
        if isinstance(value, str) and value and not sealed.get(encrypted):
            sealed[encrypted] = encrypt_credential(value)
    return sealed


def _stored(document: dict, plain: str) -> str:
    encrypted = document.get(SEALED_FIELDS[plain])
    if encrypted:
        return decrypt_credential(encrypted)
    value = document.get(plain)
    return value if isinstance(value, str) else ""


def stremio_key(document: dict) -> str:
    """The session key of a grant or sign-in attempt; documents saved before v2.0.5 hold it in plain text."""
    key = _stored(document, "auth_key")
    if not key:
        logger.warning("A stored Stremio key can't be read; check that SECRET_KEY hasn't changed")
        raise CredentialUnreadable()
    return key


def stremio_email(document: dict) -> str:
    return _stored(document, "email")


def stored_profile_pin(document: dict) -> str:
    return _stored(document, "profile_pin")


def key_filter(grant: dict) -> dict:
    """Matches the grant only while it still holds this exact key. Encryption is salted, so compare stored values."""
    field = SEALED_FIELDS["auth_key"] if grant.get(SEALED_FIELDS["auth_key"]) else "auth_key"
    return {field: grant.get(field)}


def _secret_matches(database) -> bool:
    """False when this SECRET_KEY can't open most of the credentials already encrypted.

    One that opens isn't enough: a single sign-in made under a wrong SECRET_KEY would then let the next start
    encrypt everyone else's login with it.
    """
    opened = broken = 0
    for collection, names in (
        ("stremio_user_grants", ("encrypted_password", *SEALED_FIELDS.values())),
        ("nuvio_user_grants", ("refresh_token",)),
    ):
        # Every Fernet token starts like this; older Nuvio grants may still hold a raw token.
        for name in names:
            for row in database.get_collection(collection).find({name: {"$regex": "^gAAAA"}}, {name: 1}):
                if decrypt_credential(row[name]):
                    opened += 1
                else:
                    broken += 1
    return opened >= broken


def encrypt_stored_credentials(database=None) -> int:
    """Encrypt credentials older versions saved in plain text. Runs at every start; safe in several workers at once."""
    if database is None:
        from app.services.db import db as database
    collection = database.get_collection("stremio_user_grants")
    rows = list(collection.find(
        {"$or": [{plain: {"$exists": True}} for plain in SEALED_FIELDS]},
        dict.fromkeys((*SEALED_FIELDS, *SEALED_FIELDS.values()), 1),
    ))
    if not rows:
        return 0
    if not _secret_matches(database):
        logger.error("Stored Stremio logins were not encrypted: SECRET_KEY doesn't open most of the credentials already saved")
        return 0
    changed = set()
    for row in rows:
        for plain, encrypted in SEALED_FIELDS.items():
            if plain not in row:
                continue
            value, current = row[plain], row.get(encrypted)
            update = {"$unset": {plain: ""}}
            if isinstance(value, str) and value and not (current and decrypt_credential(current)):
                update["$set"] = {encrypted: encrypt_credential(value)}
            # One field at a time, and only while both values are the ones read here: a sign-in or a
            # renewal that saves a newer key in the meantime wins.
            guard = {"_id": row["_id"], plain: value, encrypted: current if encrypted in row else {"$exists": False}}
            if collection.update_one(guard, update).modified_count:
                changed.add(row["_id"])
    logger.info("Encrypted the stored Stremio login of %d accounts", len(changed))
    return len(changed)
