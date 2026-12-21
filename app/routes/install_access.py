"""Resolve install credentials and apply the legacy UID grace period."""
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from pymongo.errors import DuplicateKeyError

from app.lib.legacy_uid import legacy_uid_ref
from app.lib.log import get_logger, user_id_var
from app.lib.notices import (
    DOMAIN_DETAIL,
    DOMAIN_SUMMARY,
    DOMAIN_TITLE,
    REINSTALL_CATEGORY,
    REINSTALL_CUTOFF_DETAIL,
    REINSTALL_CUTOFF_SUMMARY,
    REINSTALL_DETAIL,
    REINSTALL_SETTINGS,
    REINSTALL_SUMMARY,
    REINSTALL_TITLE,
    stop_working_when,
)
from app.services.db.account_cleanup import RETIRED_LEGACY_INSTALL_KEYS
from app.services.db.connection import db
from app.services.db.install_links import install_key_digest
from app.services.db.users import legacy_uid_allowed, lookup_user_key
from config import Config

logger = get_logger("http")
# Old installs keep the manifest from install day and only open details for IDs starting with
# kitsu/mal/anilist/simkl, so notice IDs use the kitsu prefix (real Kitsu IDs are numeric).
NOTICE_ID = "kitsu:anisync-notice-reinstall"
DOMAIN_NOTICE_ID = "kitsu:anisync-notice-domain"
SIMKL_PAUSED_NOTICE_ID = "kitsu:anisync-notice-simkl-paused"
NOTICE_PREFIX = "anisync:notice:"
NOTICE_ID_PREFIX = "kitsu:anisync-notice-"
_OLD_NOTICE_IDS = {"anisync:notice:reinstall": NOTICE_ID, "anisync:notice:domain": DOMAIN_NOTICE_ID}
NOTICE_CATALOG = {"type": "series", "id": "anisync_reinstall", "name": REINSTALL_TITLE}
POSTER_VERSION = "4"
LEGACY_OBSERVATIONS = "legacy_uid_observations"
DOMAIN_NOTICE_VIEWS = "domain_notice_views"
# The old-domain install keeps working, so the move is offered, not forced: the poster shows
# for this many Home screen opens. Opens closer together than DOMAIN_NOTICE_OPEN_GAP count once,
# because one visit to Home loads (and reloads) a row several times.
DOMAIN_NOTICE_OPENS = 10
DOMAIN_NOTICE_OPEN_GAP = timedelta(minutes=30)


@dataclass(frozen=True)
class InstallAccess:
    user: dict
    legacy: bool = False
    notice_only: bool = False
    # The app calls AniSync through an old domain (proxied, not redirected).
    old_domain: bool = False

    @property
    def has_notice(self) -> bool:
        return self.legacy or self.old_domain


def on_old_domain() -> bool:
    """Whether this addon request came in through one of the old AniSync domains."""
    from quart import has_request_context, request

    if not has_request_context() or not Config.ADDON_LEGACY_HOSTS:
        return False
    host = (request.host or "").split(":")[0].strip().lower().rstrip(".")
    return bool(host) and host in {h.split(":")[0].strip().lower().rstrip(".") for h in Config.ADDON_LEGACY_HOSTS}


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


def domain_notice_due(uid: str, now: datetime | None = None) -> bool:
    """Count a Home screen open for the old-domain poster and say whether it still shows."""
    now = now or datetime.now(UTC)
    try:
        views = db.get_collection(DOMAIN_NOTICE_VIEWS)
        doc = views.find_one({"_id": uid}) or {}
        last = doc.get("last_open")
        if last is not None and last.tzinfo is None:
            last = last.replace(tzinfo=UTC)
        same_open = last is not None and now - last < DOMAIN_NOTICE_OPEN_GAP
        opens = int(doc.get("opens") or 0)
        if same_open:
            return opens <= DOMAIN_NOTICE_OPENS
        if opens >= DOMAIN_NOTICE_OPENS:
            return False
        views.update_one(
            {"_id": uid},
            {"$inc": {"opens": 1}, "$set": {"last_open": now, "expires_at": now + timedelta(days=180)}},
            upsert=True,
        )
        return True
    except DuplicateKeyError:
        return True
    except Exception as error:
        logger.warning("Could not count domain notice views: %s", type(error).__name__)
        return True


def resolve_install(key: str) -> InstallAccess | None:
    user, lookup = lookup_user_key(key)
    if not user:
        return None
    old_domain = on_old_domain()
    if lookup == "token":
        return InstallAccess(user, old_domain=old_domain)
    if not legacy_uid_allowed(user, lookup):
        return None
    if lookup == "prefixed_uid" and db.get_collection(RETIRED_LEGACY_INSTALL_KEYS).find_one(
        {"_id": install_key_digest(key)}, {"_id": 1},
    ):
        return None

    now = datetime.now(UTC)
    _observe_legacy_uid(str(user["uid"]), now)
    cutoff = Config.LEGACY_UID_CUTOFF
    return InstallAccess(user, legacy=True, notice_only=cutoff is not None and now.date() >= cutoff, old_domain=old_domain)


def _site() -> tuple[str, str]:
    base = f"{Config.PROTOCOL}://{Config.REDIRECT_URL}"
    return base, f"{base}/configure"


def _poster(name: str, landscape: bool) -> dict:
    base, _ = _site()
    portrait = f"{base}/assets/{name}_poster.jpg?v={POSTER_VERSION}"
    wide = f"{base}/assets/{name}_landscape.jpg?v={POSTER_VERSION}"
    return {"poster": wide if landscape else portrait, "posterShape": "landscape" if landscape else "poster",
            "background": wide}


def reinstall_meta(*, notice_only: bool, landscape: bool = False) -> dict:
    _, configure = _site()
    when = stop_working_when(Config.LEGACY_UID_CUTOFF)
    detail = REINSTALL_CUTOFF_DETAIL if notice_only else REINSTALL_DETAIL.format(when=when)
    return {
        "id": NOTICE_ID, "type": NOTICE_CATALOG["type"], "name": REINSTALL_TITLE,
        **_poster("reinstall", landscape),
        "description": f"{detail}\n\n{configure}",
        "links": [{"name": REINSTALL_SETTINGS, "category": REINSTALL_CATEGORY, "url": configure}],
        "videos": [],
    }


def domain_meta(*, landscape: bool = False) -> dict:
    _, configure = _site()
    host = Config.REDIRECT_URL
    return {
        "id": DOMAIN_NOTICE_ID, "type": NOTICE_CATALOG["type"], "name": DOMAIN_TITLE,
        **_poster("domain", landscape),
        "description": f"{DOMAIN_DETAIL.format(host=host)}\n\n{configure}",
        "links": [{"name": REINSTALL_SETTINGS, "category": REINSTALL_CATEGORY, "url": configure}],
        "videos": [],
    }


def simkl_paused_meta(pause_until: float | None, *, landscape: bool = False) -> dict:
    _, configure = _site()
    remaining_secs = max(0.0, (pause_until - time.time())) if isinstance(pause_until, (int, float)) else 0.0
    hours = max(1, round(remaining_secs / 3600)) if remaining_secs >= 1800 else 0
    if hours >= 1:
        when = f"about {hours} h"
    elif remaining_secs > 0:
        mins = max(1, round(remaining_secs / 60))
        when = f"about {mins} min"
    else:
        when = "a little while"
    title = f"Simkl is paused for {when} (daily limit)"
    detail = (
        f"Simkl limits each account to 500 API requests per day. AniSync has paused Simkl requests "
        f"for {when} so your account can reset cleanly. Your Simkl rows and syncing will resume "
        f"automatically once the limit clears."
    )
    return {
        "id": SIMKL_PAUSED_NOTICE_ID,
        "type": NOTICE_CATALOG["type"],
        "name": title,
        **_poster("simkl_paused", landscape),
        "description": f"{detail}\n\n{configure}",
        "links": [{"name": REINSTALL_SETTINGS, "category": REINSTALL_CATEGORY, "url": configure}],
        "videos": [],
    }


def notice_metas(access: InstallAccess, *, landscape: bool = False) -> list[dict]:
    """The notices this install should show, most urgent first."""
    metas = []
    if access.legacy:
        metas.append(reinstall_meta(notice_only=access.notice_only, landscape=landscape))
    if access.old_domain:
        metas.append(domain_meta(landscape=landscape))
    return metas


def is_notice_id(meta_id: str) -> bool:
    return meta_id in (NOTICE_ID, DOMAIN_NOTICE_ID) or meta_id in _OLD_NOTICE_IDS


def notice_meta(access: InstallAccess, meta_id: str) -> dict | None:
    wanted = _OLD_NOTICE_IDS.get(meta_id, meta_id)
    meta = next((meta for meta in notice_metas(access) if meta["id"] == wanted), None)
    return {**meta, "id": meta_id} if meta else None


def add_notices(manifest: dict, access: InstallAccess) -> dict:
    """Mention the notice in the description; the poster itself leads the top rows.

    Only a cut-off old link, which has nothing else to show, gets a notice row of its own.
    """
    if not access.has_notice:
        return manifest
    if access.legacy:
        when = stop_working_when(Config.LEGACY_UID_CUTOFF)
        summary = REINSTALL_CUTOFF_SUMMARY if access.notice_only else REINSTALL_SUMMARY.format(when=when)
    else:
        summary = DOMAIN_SUMMARY.format(host=Config.REDIRECT_URL)
    if access.notice_only:
        catalog = {**NOTICE_CATALOG, "name": REINSTALL_TITLE if access.legacy else DOMAIN_TITLE}
        return {
            **manifest, "description": summary, "catalogs": [catalog],
            "resources": ["catalog", "meta"], "idPrefixes": [NOTICE_ID_PREFIX, NOTICE_PREFIX],
        }
    description = summary + (f"\n{manifest['description']}" if manifest["description"] else "")
    prefixes = [*manifest["idPrefixes"], *(p for p in (NOTICE_ID_PREFIX,) if p not in manifest["idPrefixes"])]
    resources = list(manifest["resources"])
    has_meta = any(r == "meta" or (isinstance(r, dict) and r.get("name") == "meta") for r in resources)
    if not has_meta:
        # Catalog only: serve meta for the notice poster alone, so other IDs stay with the user's meta addon.
        resources.append({"name": "meta", "types": list(manifest["types"]), "idPrefixes": [NOTICE_ID_PREFIX]})
    return {**manifest, "description": description, "resources": resources, "idPrefixes": prefixes}


