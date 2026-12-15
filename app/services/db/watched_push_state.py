"""Per-grant progress, including checkpoints for a resumable full import."""

from .connection import db
from .playback_grants import LinkConflict, account_lock, grants, selector

COLLECTION = "watched_push_state"


def consent_scope(grant: dict) -> dict:
    return {
        **selector(grant),
        "watched_sync_enabled": True,
        "watched_consent": grant["watched_consent"],
        "expired": {"$ne": True},
    }


def read_state(provider: str, grant: dict, import_token: str | None) -> dict:
    row = db[COLLECTION].find_one({"_id": f"{provider}:{grant['_id']}", "link_id": grant["link_id"]}) or {}
    if import_token is not None:
        return row.get("imported", {}) if row.get("import_token") == import_token else {}
    return row.get("titles", {})


def read_completed_marked(provider: str, grant: dict) -> set[str]:
    row = db[COLLECTION].find_one(
        {"_id": f"{provider}:{grant['_id']}", "link_id": grant["link_id"]},
        {"completed_marked": 1},
    ) or {}
    marked = row.get("completed_marked")
    return set(marked.keys()) if isinstance(marked, dict) else set()


def clear_completed_marked(provider: str, grant: dict, kitsu_ids: set[str]) -> None:
    if not kitsu_ids:
        return
    uid = grant["_id"]
    with account_lock(uid):
        if not grants(provider).find_one(consent_scope(grant), {"_id": 1}):
            raise LinkConflict()
        db[COLLECTION].update_one(
            {"_id": f"{provider}:{uid}", "link_id": grant["link_id"]},
            {"$unset": {f"completed_marked.{kid}": "" for kid in kitsu_ids}},
        )


def checkpoint(
    provider: str,
    grant: dict,
    import_token: str | None,
    confirmed: dict[str, int | str],
    *,
    completed_marked: set[str] | None = None,
) -> None:
    if not confirmed and not completed_marked:
        return
    uid = grant["_id"]
    scope = consent_scope(grant)
    if import_token is not None:
        scope["watched_full"] = import_token
    with account_lock(uid):
        if not grants(provider).find_one(scope, {"_id": 1}):
            raise LinkConflict()
        collection = db[COLLECTION]
        key = {"_id": f"{provider}:{uid}", "link_id": grant["link_id"]}
        row = collection.find_one(key) or {}
        titles = row.get("titles", {})
        imported = row.get("imported", {}) if row.get("import_token") == import_token else {}
        fields = {"uid": uid}
        for kitsu_id, progress in confirmed.items():
            fields[f"titles.{kitsu_id}"] = _highest(titles.get(kitsu_id), progress)
            if import_token is not None:
                imported[kitsu_id] = _highest(imported.get(kitsu_id), progress)
        for kitsu_id in completed_marked or ():
            fields[f"completed_marked.{kitsu_id}"] = True
        if import_token is not None and confirmed:
            fields.update(import_token=import_token, imported=imported)
        collection.update_one(key, {"$set": fields}, upsert=True)


def _highest(previous: int | str | None, confirmed: int | str) -> int | str:
    if type(previous) is int and type(confirmed) is int:
        return max(previous, confirmed)
    return confirmed
