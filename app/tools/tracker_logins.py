"""Offline maintenance for saved tracker logins. Stop all workers before making changes."""

import argparse
from collections import Counter

from app.services.secret_fields import UnreadableSecret, is_sealed, open_secret, raw_secret_collections
from app.services.secret_migration import (
    KEY_ID,
    PLAIN_SID,
    WrongSecretKey,
    _check_document,
    key_document,
    stored_fields,
)

_HASHED = {"sid": {"$regex": "^sha256:"}}


def _key_status(database):
    document = database.get_collection("secret_key_check").find_one({"_id": KEY_ID})
    if not document:
        return "not set"
    try:
        _check_document(document)
    except WrongSecretKey:
        return "does not match"
    return "matches"


def _needs_field(collection, path):
    """Whether a saved claim or account move is useless without this login.

    A move may already have removed the login it holds, so it is only dropped if that login itself is lost.
    """
    return collection == "tracker_account_claims" or (
        collection == "tracker_account_transfers" and path.startswith(("fields.", "moves."))
    )


def _scan(database, *, report=False):
    total = Counter()
    for collection, paths in raw_secret_collections(database):
        counts = {path: Counter() for path in paths}
        for _, path, name, value in stored_fields(collection, paths):
            kind = "old"
            if is_sealed(value):
                opened = open_secret(value, name, report=False)
                kind = "unreadable" if isinstance(opened, UnreadableSecret) else "readable"
            counts[path][kind] += 1
            total[kind] += 1
        if report:
            for path, count in counts.items():
                print(f"{collection.name}.{path}  to update={count['old']}  readable={count['readable']}  "
                      f"unreadable={count['unreadable']}")
    return total


def _change_fields(database, restore):
    for collection, paths in raw_secret_collections(database):
        for key, path, name, value in stored_fields(collection, paths):
            if not is_sealed(value):
                continue
            opened = open_secret(value, name, report=False)
            guard = {"_id": key, path: value}
            if restore:
                if isinstance(opened, UnreadableSecret):
                    raise ValueError("Unreadable login")
                collection.update_one(guard, {"$set": {path: opened}})
            elif isinstance(opened, UnreadableSecret):
                if _needs_field(collection.name, path):
                    collection.delete_one(guard)
                else:
                    update = {"$unset": {path: ""}}
                    if collection.name == "kitsu_user_grants":
                        update["$set"] = {"token_expired": True}
                    collection.update_one(guard, update)


def run(database, command, yes=False):
    counts = _scan(database, report=True)
    sessions = database.get_collection("sessions")
    hashed = sessions.count_documents(_HASHED)
    old = sessions.count_documents({"sid": PLAIN_SID})
    print(f"sessions.sid  to update={old}  current={hashed}")
    key = _key_status(database)
    print(f"SECRET_KEY check: {key}")
    if command == "check":
        return 0
    restore = command == "prepare-downgrade"
    if restore:
        if counts["unreadable"] or key == "does not match":
            print("Some values cannot be read. Nothing changed. Check SECRET_KEY.")
            return 1
        print(f"Prepare {counts['readable']} fields for 2.0.6 or older, delete {hashed} sessions and remove the key check.")
    elif command == "forget-unreadable":
        print(f"Remove {counts['unreadable']} unreadable fields, deleting affected claims and transfers. "
              "Mark affected Kitsu grants expired and replace the key check.")
    else:
        raise ValueError("Unknown command")
    if not yes:
        print("Dry run. Stop the app and add --yes to apply.")
        return 0

    _change_fields(database, restore)
    left = _scan(database)
    if left["unreadable"] or (restore and left["readable"]):
        print("Some fields still need work. Keep the app stopped and run the command again.")
        return 1
    checks = database.get_collection("secret_key_check")
    if restore:
        sessions.delete_many(_HASHED)
        if sessions.count_documents(_HASHED):
            print("Some sessions remain. Keep the app stopped and run the command again.")
            return 1
        checks.delete_one({"_id": KEY_ID})
    else:
        checks.replace_one({"_id": KEY_ID}, key_document(), upsert=True)
    print("Done.")
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("check", "prepare-downgrade", "forget-unreadable"))
    parser.add_argument("--yes", action="store_true", help="Apply changes with the app stopped")
    args = parser.parse_args()
    try:
        from app.services.mongo import db

        return run(db, args.command, args.yes)
    except Exception as error:
        print(f"Command failed ({type(error).__name__}).")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
