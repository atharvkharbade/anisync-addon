"""Check SECRET_KEY before serving and bring saved logins and sessions to the current format."""

import asyncio
from itertools import batched
from threading import Event

from pymongo import UpdateOne
from pymongo.errors import DuplicateKeyError

from app.lib.log import get_logger
from app.lib.mongo_session import hashed_sid
from app.services import secret_fields
from app.services.secret_fields import UnreadableSecret, is_sealed, open_secret, raw_secret_collections, seal_secret
from config import Config

logger = get_logger("http")
KEY_ID = "tracker_logins"
_KEY_NAME = "secret_key_check"
_KEY_TEXT = "AniSync tracker logins"
_LEASE = "encrypt_tracker_logins"
_DURATION = 60
_PLAIN = {"$type": "string", "$ne": ""}
PLAIN_SID = {**_PLAIN, "$not": {"$regex": "^sha256:"}}


class WrongSecretKey(RuntimeError):
    def __init__(self):
        super().__init__("SECRET_KEY changed. Put the old one back, or see the README for the offline command.")


def key_document():
    return {"_id": KEY_ID, "check": seal_secret(_KEY_TEXT, _KEY_NAME)}


def stored_fields(collection, paths, *, plain_only=False):
    """One projected scan per collection. Yield individual fields for independent guarded writes."""
    condition = _PLAIN if plain_only else {"$exists": True}
    query = {"$or": [{path: condition} for path in paths]}
    for row in collection.find(query, dict.fromkeys(paths, 1)):
        for path, name in paths.items():
            value = row
            for part in path.split("."):
                value = value.get(part) if isinstance(value, dict) else None
            if (isinstance(value, str) and value) or (not plain_only and is_sealed(value)):
                yield row["_id"], path, name, value


def _check_document(document):
    value = document and document.get("check")
    if not is_sealed(value) or open_secret(value, _KEY_NAME, report=False) != _KEY_TEXT:
        raise WrongSecretKey()


def check_key(database):
    if Config.SECRET_KEY in ("change-me-in-production", "change-me-to-a-long-random-string"):
        logger.warning("SECRET_KEY is a public example. Anyone who knows it can read saved logins.")
    checks = database.get_collection("secret_key_check")
    document = checks.find_one({"_id": KEY_ID})
    if document:
        _check_document(document)
        return True

    opened = broken = 0
    for collection, paths in raw_secret_collections(database):
        for _, _, name, value in stored_fields(collection, paths):
            if is_sealed(value):
                if isinstance(open_secret(value, name, report=False), UnreadableSecret):
                    broken += 1
                else:
                    opened += 1
    if broken > opened:
        raise WrongSecretKey()
    if not opened:
        from app.services.stremio_credentials import _secret_matches

        if not _secret_matches(database):
            logger.error("SECRET_KEY doesn't match saved Stremio or Nuvio logins. New tracker logins aren't encrypted until the key is fixed.")
            return False
    try:
        checks.insert_one(key_document())
    except DuplicateKeyError:
        _check_document(checks.find_one({"_id": KEY_ID}))
    return True


def _logins(collection, paths):
    for key, path, name, value in stored_fields(collection, paths, plain_only=True):
        yield key, path, value, seal_secret(value, name)


def _sessions(collection):
    for row in collection.find({"sid": PLAIN_SID}, {"sid": 1}):
        yield row["_id"], "sid", row["sid"], hashed_sid(row["sid"])


def _write_batches(collection, fields, lost):
    attempted = changed = 0
    for batch in batched(fields, 500):
        if lost.is_set():
            raise RuntimeError("Write lease lost")
        writes = [
            UpdateOne({"_id": key, path: value}, {"$set": {path: protected}})
            for key, path, value, protected in batch
        ]
        attempted += len(writes)
        changed += collection.bulk_write(writes, ordered=False).modified_count
    return attempted, changed


def convert(database, lost):
    attempted = changed = 0
    collections = list(raw_secret_collections(database))
    for collection, paths in collections:
        found, written = _write_batches(collection, _logins(collection, paths), lost)
        attempted += found
        changed += written
    sessions = database.get_collection("sessions")
    found, hashed = _write_batches(sessions, _sessions(sessions), lost)
    if attempted or found:
        remaining = sum(1 for collection, paths in collections for _ in stored_fields(collection, paths, plain_only=True))
        plain_sessions = sessions.count_documents({"sid": PLAIN_SID})
        logger.info("Login protection ready: %d fields and %d sessions updated, %d fields and %d sessions left",
                    changed, hashed, remaining, plain_sessions)


async def _convert_under_lease(database) -> bool:
    from app.services.db.write_leases import claim_write_lease, release_write_lease, renew_write_lease

    while not (owner := await asyncio.to_thread(claim_write_lease, _LEASE, _DURATION, database=database)):
        await asyncio.sleep(0.25)
    lost = Event()
    task = asyncio.create_task(asyncio.to_thread(convert, database, lost))
    try:
        while not task.done():
            done, _ = await asyncio.wait([task], timeout=_DURATION / 3)
            if not done and not await asyncio.to_thread(renew_write_lease, _LEASE, owner, _DURATION, database=database):
                # Another worker may now hold the lease. Wait for it and check again.
                return False
        await task
        return True
    finally:
        lost.set()
        await asyncio.gather(task, return_exceptions=True)
        await asyncio.to_thread(release_write_lease, _LEASE, owner, database=database)


async def migrate_secrets(database):
    try:
        secret_fields.ENCRYPT_WRITES = await asyncio.to_thread(check_key, database)
    except WrongSecretKey:
        raise
    except Exception as error:
        raise RuntimeError(f"Could not check SECRET_KEY ({type(error).__name__})") from None
    if secret_fields.ENCRYPT_WRITES:
        try:
            while not await _convert_under_lease(database):
                await asyncio.sleep(0.25)
        except Exception as error:
            logger.error("Could not update saved logins and sessions: %s", type(error).__name__)
