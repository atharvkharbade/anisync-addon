"""Resolve install credentials and apply the legacy UID grace period."""
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from pymongo.errors import DuplicateKeyError

from app.lib.legacy_uid import legacy_uid_ref
from app.lib.log import get_logger, user_id_var
from app.lib.notices import (
    REINSTALL_CATEGORY,
    REINSTALL_CUTOFF_DETAIL,
    REINSTALL_DETAIL,
    REINSTALL_SETTINGS,
    REINSTALL_SUMMARY,
    REINSTALL_TITLE,
)
from app.services.db.account_cleanup import RETIRED_LEGACY_INSTALL_KEYS
from app.services.db.connection import db
from app.services.db.install_links import install_key_digest
from app.services.db.users import legacy_uid_allowed, lookup_user_key
from config import Config

logger = get_logger("http")
NOTICE_ID = "anisync:notice:reinstall"
NOTICE_PREFIX = "anisync:notice:"
NOTICE_CATALOG = {"type": "series", "id": "anisync_reinstall", "name": REINSTALL_TITLE}
LEGACY_OBSERVATIONS = "legacy_uid_observations"


@dataclass(frozen=True)
class InstallAccess:
    user: dict
    legacy: bool = False
    notice_only: bool = False


def _observe_legacy_uid(uid: str, now: datetime) -> None:
    uid_ref = legacy_uid_ref(uid)
    day = now.date().isoformat()
    log_scope = user_id_var.set(None)
    try:
        result = db.get_collection(LEGACY_OBSERVATIONS).update_one(
            {"_id": f"{uid_ref}:{day}"},
            {"$setOnInsert": {"uid_ref": uid_ref, "day": day, "expires_at": now + timedelta(days=90)}},
            upsert=True,
        )
        if result.upserted_id is not None:
            logger.info("Legacy UID install used uid_ref=%s", uid_ref)
    except DuplicateKeyError:
        # A competing worker recorded the same account and day.
        pass
    except Exception as error:
        logger.warning("Could not record legacy UID usage: %s", type(error).__name__)
    finally:
        user_id_var.reset(log_scope)


def resolve_install(key: str) -> InstallAccess | None:
    user, lookup = lookup_user_key(key)
    if not user:
        return None
    if lookup == "token":
        return InstallAccess(user)
    if not legacy_uid_allowed(user, lookup):
        return None
    if lookup == "prefixed_uid" and db.get_collection(RETIRED_LEGACY_INSTALL_KEYS).find_one(
        {"_id": install_key_digest(key)}, {"_id": 1},
    ):
        return None

    now = datetime.now(UTC)
    _observe_legacy_uid(str(user["uid"]), now)
    cutoff = Config.LEGACY_UID_CUTOFF
    return InstallAccess(user, legacy=True, notice_only=cutoff is not None and now.date() >= cutoff)


def reinstall_meta(*, notice_only: bool) -> dict:
    base = f"{Config.PROTOCOL}://{Config.REDIRECT_URL}"
    settings = f"{base}/configure"
    detail = REINSTALL_CUTOFF_DETAIL if notice_only else REINSTALL_DETAIL
    return {
        "id": NOTICE_ID, "type": NOTICE_CATALOG["type"], "name": REINSTALL_TITLE,
        # A portrait card that says what to do; the square logo was cropped and read like a normal show.
        "poster": f"{base}/assets/reinstall_poster.png", "posterShape": "poster",
        "description": f"{detail}\n\n{settings}",
        "links": [{"name": REINSTALL_SETTINGS, "category": REINSTALL_CATEGORY, "url": settings}],
        "videos": [],
    }


def add_reinstall_notice(manifest: dict, *, notice_only: bool) -> dict:
    # Copy shared manifest containers before adding legacy-only data.
    description = REINSTALL_CUTOFF_DETAIL if notice_only else REINSTALL_SUMMARY
    if manifest["description"] and not notice_only:
        description += f"\n{manifest['description']}"
    if notice_only:
        return {
            **manifest, "description": description, "catalogs": [NOTICE_CATALOG.copy()],
            "resources": ["catalog", "meta"], "idPrefixes": [NOTICE_PREFIX],
        }
    return {
        **manifest, "description": description, "catalogs": [NOTICE_CATALOG.copy(), *manifest["catalogs"]],
        "resources": [*manifest["resources"], *(name for name in ("catalog", "meta") if name not in manifest["resources"])],
        "idPrefixes": [*manifest["idPrefixes"], NOTICE_PREFIX],
    }
