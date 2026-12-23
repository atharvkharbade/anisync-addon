"""Where AniSync sits in a linked Stremio or Nuvio addon list.

Both apps ask addons for a title's details in list order and use the first answer, so an addon
above AniSync whose meta resource also covers kitsu:/mal:/anilist: IDs replaces AniSync's seasons
and episodes. AniSync can move itself just above the first such addon, leaving the rest of the
user's order (and their Home rows) as it was.
"""
import asyncio

from app.api import nuvio, stremio
from app.lib.addon_url import owns_manifest_url
from app.lib.log import get_logger
from app.services.stremio_credentials import stremio_key

logger = get_logger("auth")
OUR_IDS = ("kitsu:1", "mal:1", "anilist:1", "simkl:1")
OUR_TYPES = frozenset(("anime", "series", "movie"))


def meta_rules(manifest: dict) -> list[dict]:
    """The meta resource's types and id prefixes, without the rest of the manifest."""
    if not isinstance(manifest, dict):
        return []
    resources = manifest.get("resources")
    if not isinstance(resources, list):
        return []
    top_types = manifest.get("types") if isinstance(manifest.get("types"), list) else []
    top_prefixes = manifest.get("idPrefixes") if isinstance(manifest.get("idPrefixes"), list) else None
    rules = []
    for resource in resources:
        name = resource if isinstance(resource, str) else resource.get("name") if isinstance(resource, dict) else None
        if name != "meta":
            continue
        own = resource if isinstance(resource, dict) else {}
        own_types = own.get("types") if isinstance(own.get("types"), list) else None
        own_prefixes = own.get("idPrefixes") if isinstance(own.get("idPrefixes"), list) else None
        types = own_types if own_types else top_types
        prefixes = own_prefixes if own_prefixes else top_prefixes
        rules.append({
            "types": [str(value)[:40] for value in types][:20],
            "idPrefixes": [str(value)[:60] for value in prefixes][:60] if prefixes else None,
        })
    return rules


def takes_our_shows(rules: list[dict]) -> bool:
    """Whether the app would ask this addon for AniSync's titles (no prefixes means every ID)."""
    return any(
        OUR_TYPES.intersection(rule["types"])
        and (not rule["idPrefixes"] or any(prefix and our.startswith(prefix) for prefix in rule["idPrefixes"] for our in OUR_IDS))
        for rule in rules
    )


def _moved_above(items: list, is_mine, target) -> list:
    """AniSync's entries placed just before ``target``, everything else in its original order."""
    mine = [item for item in items if is_mine(item)]
    others = [item for item in items if not is_mine(item)]
    at = next(index for index, item in enumerate(others) if item is target)
    return others[:at] + mine + others[at:]


# ── Stremio ──────────────────────────────────────────────────────────────────

def _stremio_takes_over(addon: dict) -> bool:
    return takes_our_shows(meta_rules(addon.get("manifest")))


def stremio_install_index(addons: list[dict]) -> int:
    """Just above the first addon that would take over AniSync's shows, otherwise at the end."""
    return next((index for index, addon in enumerate(addons) if _stremio_takes_over(addon)), len(addons))


def stremio_reordered(addons: list[dict], is_mine) -> list[dict] | None:
    """The collection with AniSync just above the first addon that takes over, or None if none does."""
    first_mine = next((index for index, addon in enumerate(addons) if is_mine(addon)), None)
    if first_mine is None:
        return None
    target = next((addon for addon in addons[:first_mine] if _stremio_takes_over(addon)), None)
    return _moved_above(addons, is_mine, target) if target is not None else None


def stremio_entries(addons: list[dict], is_mine) -> list[dict]:
    entries = []
    for addon in addons:
        manifest = addon.get("manifest") if isinstance(addon.get("manifest"), dict) else {}
        entries.append({
            "name": str(manifest.get("name") or "")[:80],
            "mine": bool(is_mine(addon)),
            "meta": meta_rules(manifest),
        })
    return entries


async def _with_stremio_key(grant: dict, operation):
    try:
        return await operation(stremio_key(grant))
    except stremio.InvalidKey:
        from app.services.db.playback_grants import expire
        from app.services.stremio_renewal import renew_stremio_session
        new_key = await renew_stremio_session(grant)
        if not new_key:
            expire("stremio", grant)
            return "expired"
        try:
            return await operation(new_key)
        except stremio.InvalidKey:
            expire("stremio", grant)
            return "expired"


async def stremio_status(grant: dict, is_mine):
    async def read(key):
        addons, _ = await stremio.addon_collection_get(key)
        return stremio_entries(addons, is_mine)
    return await _with_stremio_key(grant, read)


async def stremio_move(grant: dict, is_mine) -> str:
    if not grant.get("can_manage_addons"):
        return "no_permission"

    async def move(key):
        addons, modified = await stremio.addon_collection_get(key)
        reordered = stremio_reordered(addons, is_mine)
        if reordered is None:
            return "already_fine" if any(is_mine(addon) for addon in addons) else "not_installed"
        latest, latest_modified = await stremio.addon_collection_get(key)
        if latest_modified != modified or latest != addons:
            from app.services.db.playback_grants import LinkConflict
            raise LinkConflict()
        await stremio.addon_collection_set(key, reordered)
        return "moved"
    return await _with_stremio_key(grant, move)


def stremio_is_mine(user: dict):
    from app.services.stremio_catalog_push import _matches
    return lambda addon: _matches(addon, user)


# ── Nuvio ────────────────────────────────────────────────────────────────────

def nuvio_new_orders(rows: list[dict], is_mine, above_url: str) -> dict[str, int] | None:
    """Row id -> new sort_order with AniSync just above the row for ``above_url``.

    None when that row isn't above AniSync any more (the list changed since the user looked).
    """
    ordered = sorted(rows, key=lambda row: row["sort_order"])
    first_mine = next((index for index, row in enumerate(ordered) if is_mine(row)), None)
    if first_mine is None:
        return None
    target = next((row for row in ordered[:first_mine] if row.get("url") == above_url), None)
    if target is None:
        return None
    wanted = _moved_above(ordered, is_mine, target)
    return {row["id"]: index for index, row in enumerate(wanted) if row["sort_order"] != index}


def nuvio_entries(rows: list[dict], is_mine) -> list[dict]:
    # Nuvio only stores URLs. The owner's browser reads each manifest (addons allow it), so
    # AniSync's server never fetches addresses a user put in their list.
    return [
        {"mine": True} if is_mine(row) else {"url": row["url"]}
        for row in sorted(rows, key=lambda row: row["sort_order"])
        if isinstance(row.get("url"), str)
    ]


async def nuvio_effective_profile(token: str, grant: dict) -> tuple[nuvio.Profile, bool]:
    """Resolve the profile whose addon list applies, and whether it inherits from primary."""
    from app.services import nuvio_user_auth
    profiles = await nuvio.profiles(token, grant["account_id"])
    profile = nuvio_user_auth.linked_profile(profiles, grant)
    if profile.uses_primary_addons and profile.index != 1:
        return nuvio.select_profile(profiles, 1), True
    return profile, False


async def nuvio_rows(token: str, grant: dict, *, profile_index: int | None = None) -> list[dict]:
    if profile_index is None:
        profile, _ = await nuvio_effective_profile(token, grant)
        profile_index = profile.index
    rows = await nuvio.addon_rows(token, grant["account_id"], profile_index)
    if any(type(row.get("sort_order")) is not int or not isinstance(row.get("id"), str) for row in rows):
        raise nuvio.NuvioError()
    return rows


async def nuvio_make_room_at_top(token: str, rows: list[dict]) -> int:
    """A sort_order above every row, shifting the list down when 0 or below is taken."""
    lowest = min((row["sort_order"] for row in rows), default=1)
    if lowest > 0:
        return lowest - 1
    shift = 1 - lowest
    for row in sorted(rows, key=lambda row: row["sort_order"], reverse=True):
        await nuvio.set_addon_order(token, row["id"], row["sort_order"] + shift)
    return 0


async def nuvio_install_position(token: str, rows: list[dict], *, above_url: str = "", last: bool = False) -> int:
    """Where a fresh install goes, like Stremio: just above the addon that would take over AniSync's shows.

    Nuvio only stores URLs, so the owner's browser reads the manifests and says which row that is
    (``above_url``), or that none is (``last``). Without either, or if that row is gone, AniSync goes
    first, which is always safe.
    """
    ordered = sorted(rows, key=lambda row: row["sort_order"])
    if above_url:
        at = next((index for index, row in enumerate(ordered) if row.get("url") == above_url), None)
        if at:
            target = ordered[at]["sort_order"]
            if target - ordered[at - 1]["sort_order"] > 1:
                return target - 1
            # Shift the target and everything below it down one, bottom first so no two rows share a slot.
            for row in reversed(ordered[at:]):
                await nuvio.set_addon_order(token, row["id"], row["sort_order"] + 1)
            return target
    elif last:
        # No addon takes over AniSync's shows, so it goes last and the user's rows keep their places.
        return max((row["sort_order"] for row in ordered), default=-1) + 1
    return await nuvio_make_room_at_top(token, rows)


async def nuvio_move(token: str, grant: dict, user: dict, above_url: str, *, profile_index: int | None = None) -> str:
    rows = await (nuvio_rows(token, grant, profile_index=profile_index) if profile_index is not None else nuvio_rows(token, grant))
    is_mine = lambda row: owns_manifest_url(row.get("url"), user)  # noqa: E731
    if not any(is_mine(row) for row in rows):
        return "not_installed"
    changes = nuvio_new_orders(rows, is_mine, above_url)
    if changes is None:
        return "changed"
    old_by_id = {row["id"]: row["sort_order"] for row in rows}
    # Shift rows moving downward in descending order first, then move upward rows into the vacated slots.
    downward = sorted(
        ((row_id, order) for row_id, order in changes.items() if order > old_by_id[row_id]),
        key=lambda item: old_by_id[item[0]],
        reverse=True,
    )
    upward = sorted(
        ((row_id, order) for row_id, order in changes.items() if order < old_by_id[row_id]),
        key=lambda item: item[1],
    )
    for row_id, order in (*downward, *upward):
        await nuvio.set_addon_order(token, row_id, order)
    return "moved"


async def status(user: dict, stremio_grant: dict | None, nuvio_grant: dict | None) -> dict:
    """Each linked app's addon list, trimmed to what the takeover check needs."""
    from app.services import nuvio_user_auth

    if user.get("catalog_only"):
        # Catalog only wants the other addon's details, so an addon above AniSync is no conflict.
        return {"stremio": None, "nuvio": None}

    async def stremio_part():
        if not stremio_grant or stremio_grant.get("expired"):
            return None
        result = await stremio_status(stremio_grant, stremio_is_mine(user))
        return {"entries": result, "can_move": bool(stremio_grant.get("can_manage_addons"))} if isinstance(result, list) else None

    async def nuvio_part():
        if not nuvio_grant or nuvio_grant.get("expired"):
            return None

        async def read(token):
            profile, inherits_primary = await nuvio_effective_profile(token, nuvio_grant)
            rows = await nuvio_rows(token, nuvio_grant, profile_index=profile.index)
            return rows, inherits_primary

        rows, inherits_primary = await nuvio_user_auth.with_access(nuvio_grant, read)
        return {
            "entries": nuvio_entries(rows, lambda row: owns_manifest_url(row.get("url"), user)),
            # Inheriting secondary profiles share the primary profile's addons; don't reorder silently.
            "can_move": not inherits_primary,
        }

    async def safe(part, name):
        try:
            async with asyncio.timeout(15):
                return await part()
        except Exception as error:
            logger.info("%s addon order unavailable: %s", name, type(error).__name__)
            return None

    stremio_result, nuvio_result = await asyncio.gather(safe(stremio_part, "Stremio"), safe(nuvio_part, "Nuvio"))
    return {"stremio": stremio_result, "nuvio": nuvio_result}
