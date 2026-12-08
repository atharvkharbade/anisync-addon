from .preferences import is_catalog_dubbed_enabled


def _dub_language(user, catalog_id: str) -> str:
    cat_cfg = (user.get("catalog_configs", {}) or {}).get(catalog_id, {})
    return (
        (cat_cfg.get("dub_language") or cat_cfg.get("dubbed_language"))
        if isinstance(cat_cfg, dict) else None
    ) or user.get("dub_language") or user.get("dubbed_language", "english")


async def apply_catalog_dub_filter(metas, user, catalog_id: str):
    """
    Filters catalog metas to only dubbed anime if dubbed filtering is enabled for this catalog.
    """
    if not metas or not user:
        return metas

    if is_catalog_dubbed_enabled(user, catalog_id):
        from app.services.dub_service import filter_dubbed
        metas = await filter_dubbed(metas, language=_dub_language(user, catalog_id))

    return metas


async def prefilter_dubbed_entries(entries, user, catalog_id: str, key, *, prefer=("anilist", "simkl"), blocked_kitsu_ids=()):
    """
    Filter raw tracker entries to dubbed titles before sorting and paging, so a
    page is never emptied by the dub filter. ``key`` maps an entry to
    {"id": "<prefix>:<id>", "mal_id": ..., "anilist_id": ..., "simkl_id": ...}.
    ``prefer`` is the order the catalog's formatter resolves Kitsu ids in;
    ``blocked_kitsu_ids`` are Kitsu ids a non-native row may not borrow.
    A ref's ``fallback_id`` is used when no local Kitsu mapping was found.
    Returns (entries, applied).
    """
    if not user or not is_catalog_dubbed_enabled(user, catalog_id):
        return entries, False
    if not entries:
        return entries, True
    from app.services.dub_service import filter_dubbed

    entries = list(entries)
    refs = [key(entry) if isinstance(entry, dict) else None for entry in entries]
    refs = [dict(ref) if isinstance(ref, dict) else {} for ref in refs]
    await _add_local_kitsu_ids(refs, prefer, {str(value) for value in blocked_kitsu_ids})
    for ref in refs:
        if ref.get("fallback_id") and not str(ref.get("id", "")).startswith("kitsu:"):
            ref["id"] = ref["fallback_id"]
    by_ref = {id(ref): entry for ref, entry in zip(refs, entries)}
    kept = await filter_dubbed(refs, language=_dub_language(user, catalog_id))
    return [by_ref[id(ref)] for ref in kept], True


def _digits(value) -> str:
    text = str(value or "")
    return text if text.isascii() and text.isdigit() and len(text) <= 18 else ""


async def _add_local_kitsu_ids(refs, prefer=("anilist", "simkl"), blocked=frozenset()) -> None:
    """
    Give refs without a direct MAL id the Kitsu id the catalog formatter would use
    (local mappings only), so titles reachable as AniList/Simkl -> Kitsu -> MAL keep
    passing the dub filter as they did when it ran on finished metas.
    """
    pending = [
        ref for ref in refs
        if not _digits(ref.get("mal_id")) and not str(ref.get("id", "")).startswith("kitsu:")
        and (_digits(ref.get("anilist_id")) or _digits(ref.get("simkl_id")))
    ]
    if not pending:
        return
    import asyncio

    from app.lib.id_resolver import bulk_resolve_to_kitsu_local

    anilist_ids = sorted({_digits(ref.get("anilist_id")) for ref in pending} - {""})
    simkl_ids = sorted({_digits(ref.get("simkl_id")) for ref in pending} - {""})
    try:
        mappings = await asyncio.to_thread(
            bulk_resolve_to_kitsu_local, anilist_ids=anilist_ids, simkl_ids=simkl_ids,
        ) or {}
    except Exception:
        return
    for ref in pending:
        for source in prefer:
            source_id = _digits(ref.get(f"{source}_id"))
            kitsu_id = str(mappings.get(f"{source}:{source_id}") or "") if source_id else ""
            if _digits(kitsu_id) and kitsu_id not in blocked:
                ref["id"] = f"kitsu:{kitsu_id}"
                break
