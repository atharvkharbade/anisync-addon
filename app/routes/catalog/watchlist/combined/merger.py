from collections import defaultdict

from app.routes.catalog.formatting import parse_iso_timestamp

_PRIMARY_IDS = ("mal_id", "anilist_id")
_EXTERNAL_IDS = ("mal_id", "anilist_id", "simkl_id")


def _has_primary_agreement(aliases: dict, matched: list[dict]) -> bool:
    for field in _PRIMARY_IDS:
        alias_val = aliases.get(field)
        if alias_val and any(item.get(field) == alias_val for item in matched):
            return True
    return False


def get_simkl_ids(item) -> dict:
    """
    Extracts IDs dictionary from a Simkl item regardless of structure (show/anime/direct).
    """
    if not isinstance(item, dict):
        return {}
    if "show" in item and isinstance(item["show"], dict):
        return item["show"].get("ids") or {}
    elif "anime" in item and isinstance(item["anime"], dict):
        return item["anime"].get("ids") or {}
    return item.get("ids") or {}


def merge_tracker_entries(mal_entries, anilist_entries, simkl_entries, kitsu_entries=(), kitsu_aliases=None) -> list[dict]:
    """
    Deduplicate one status bucket using tracker IDs and authoritative Kitsu aliases.
    """
    # 1. Match AniList entries and MAL entries
    al_by_mal_id = {}
    al_by_al_id = {}
    for entry in anilist_entries:
        if not isinstance(entry, dict) or not isinstance(entry.get("media"), dict):
            continue
        al_id = str(entry["media"]["id"])
        al_by_al_id[al_id] = entry

        id_mal = entry["media"].get("idMal")
        if id_mal:
            al_by_mal_id[str(id_mal)] = entry

    # 2. Match Simkl entries
    simkl_by_mal_id = {}
    simkl_by_al_id = {}

    for entry in simkl_entries:
        ids = get_simkl_ids(entry)
        s_mal = ids.get("mal")
        if s_mal:
            simkl_by_mal_id[str(s_mal)] = entry
        s_al = ids.get("anilist")
        if s_al:
            simkl_by_al_id[str(s_al)] = entry

    combined_items = []
    processed_mal_ids = set()
    processed_al_ids = set()
    processed_simkl_ids = set()

    for mal_item in mal_entries:
        if not isinstance(mal_item, dict) or not isinstance(mal_item.get("node"), dict):
            continue
        mal_id = str(mal_item["node"]["id"])
        processed_mal_ids.add(mal_id)

        al_entry = al_by_mal_id.get(mal_id)
        al_id = None
        if al_entry:
            al_id = str(al_entry["media"]["id"])
            processed_al_ids.add(al_id)

        simkl_entry = simkl_by_mal_id.get(mal_id)
        if not simkl_entry and al_id:
            simkl_entry = simkl_by_al_id.get(al_id)

        simkl_id = None
        if simkl_entry:
            simkl_id = str(get_simkl_ids(simkl_entry).get("simkl") or "")
            if simkl_id:
                processed_simkl_ids.add(simkl_id)

        combined_items.append(
            {
                "mal_item": mal_item,
                "anilist_item": al_entry,
                "simkl_item": simkl_entry,
                "mal_id": mal_id,
                "anilist_id": al_id,
                "simkl_id": simkl_id,
            }
        )

    for al_entry in anilist_entries:
        if not isinstance(al_entry, dict) or not isinstance(al_entry.get("media"), dict):
            continue
        al_id = str(al_entry["media"]["id"])
        if al_id in processed_al_ids:
            continue

        processed_al_ids.add(al_id)
        mal_id = str(al_entry["media"].get("idMal") or "") or None
        if mal_id:
            processed_mal_ids.add(mal_id)

        simkl_entry = simkl_by_al_id.get(al_id)
        if not simkl_entry and mal_id:
            simkl_entry = simkl_by_mal_id.get(mal_id)

        simkl_id = None
        if simkl_entry:
            simkl_id = str(get_simkl_ids(simkl_entry).get("simkl") or "")
            if simkl_id:
                processed_simkl_ids.add(simkl_id)

        combined_items.append(
            {
                "mal_item": None,
                "anilist_item": al_entry,
                "simkl_item": simkl_entry,
                "mal_id": mal_id,
                "anilist_id": al_id,
                "simkl_id": simkl_id,
            }
        )

    for simkl_item in simkl_entries:
        ids = get_simkl_ids(simkl_item)
        simkl_id = str(ids.get("simkl") or "")
        if not simkl_id or simkl_id in processed_simkl_ids:
            continue

        processed_simkl_ids.add(simkl_id)
        mal_id = str(ids.get("mal") or "") or None
        al_id = str(ids.get("anilist") or "") or None

        combined_items.append(
            {
                "mal_item": None,
                "anilist_item": None,
                "simkl_item": simkl_item,
                "mal_id": mal_id,
                "anilist_id": al_id,
                "simkl_id": simkl_id,
            }
        )

    return _merge_kitsu_items(combined_items, kitsu_entries, kitsu_aliases or {}) if kitsu_entries else combined_items


def _normalize_kitsu_item(entry):
    if not isinstance(entry, dict):
        return None
    kitsu_id = str(entry.get("kitsu_id") or "")
    if len(kitsu_id) > 12 or not kitsu_id.isascii() or not kitsu_id.isdecimal() or int(kitsu_id) == 0:
        return None
    anime = entry.get("anime")
    anime = anime.copy() if isinstance(anime, dict) else {}
    for field in ("titles", "posterImage"):
        if not isinstance(anime.get(field), dict):
            anime[field] = {}
    episodes = str(anime.get("episodeCount") or "")
    anime["episodeCount"] = int(episodes) if episodes.isascii() and episodes.isdecimal() and len(episodes) < 6 else 0
    progress = str(entry.get("progress") or "")
    progress = int(progress) if progress.isascii() and progress.isdecimal() and len(progress) < 6 else 0
    rating = entry.get("ratingTwenty")
    rating = rating if isinstance(rating, (int, float)) and 0 < rating <= 20 else 0
    return {**entry, "kitsu_id": str(int(kitsu_id)), "anime": anime, "progress": progress, "ratingTwenty": rating}


def _merge_kitsu_items(combined_items, entries, kitsu_aliases):
    native = {}
    for raw in entries:
        item = _normalize_kitsu_item(raw)
        if item is None:
            continue
        kid = item["kitsu_id"]
        prior = native.get(kid)
        if prior is None or parse_iso_timestamp(item.get("updatedAt")) > parse_iso_timestamp(prior.get("updatedAt")):
            native[kid] = item

    by_alias = defaultdict(set)
    for index, item in enumerate(combined_items):
        for field in _EXTERNAL_IDS:
            if item.get(field):
                by_alias[field, item[field]].add(index)
    alias_owners = defaultdict(set)
    group_owners = defaultdict(set)
    linked = {}
    for kid in native:
        keys = tuple(kitsu_aliases.get(kid, {}).items())
        matches = set()
        for key in keys:
            alias_owners[key].add(kid)
            matches.update(by_alias[key])
        aliases = kitsu_aliases.get(kid, {})
        if _has_primary_agreement(aliases, [combined_items[index] for index in matches]):
            # Simkl groups seasons under one show, so a row reached only through simkl_id may be
            # another season. Once MAL/AniList agree, drop rows whose own MAL/AniList IDs differ.
            matches = {
                index for index in matches
                if all(
                    not aliases.get(field) or not combined_items[index].get(field)
                    or combined_items[index][field] == aliases[field]
                    for field in _PRIMARY_IDS
                )
            }
        for index in matches:
            group_owners[index].add(kid)
        linked[kid] = sorted(matches)

    removed = set()
    for kid, entry in native.items():
        aliases = kitsu_aliases.get(kid, {})
        indexes = linked[kid]
        matched = [combined_items[index] for index in indexes]
        ids = [aliases, *matched]
        primary_agreed = _has_primary_agreement(aliases, matched)
        # Simkl groups seasons under one show, so a simkl_id mismatch only blocks when MAL/AniList don't agree.
        conflict_fields = _PRIMARY_IDS if primary_agreed else _EXTERNAL_IDS
        conflict = (
            any(
                len(alias_owners[key]) > 1
                for key in aliases.items()
                if not (primary_agreed and key[0] == "simkl_id")
            )
            or any(len(group_owners[index]) > 1 for index in indexes)
            or any(len({item[field] for item in ids if item.get(field)}) > 1 for field in conflict_fields)
        )
        combined = dict.fromkeys((*_EXTERNAL_IDS, "mal_item", "anilist_item", "simkl_item"))
        if not conflict:
            combined.update({key: value for item in reversed(ids) for key, value in item.items() if value})
        combined.update(kitsu_item=entry, kitsu_id=kid)
        if indexes and not conflict:
            combined_items[indexes[0]] = combined
            removed.update(indexes[1:])
        else:
            combined_items.append(combined)
    return [item for index, item in enumerate(combined_items) if index not in removed]
