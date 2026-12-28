from datetime import UTC, datetime, timedelta

from app.lib.log import get_logger

from .connection import db
from .kitsu_grants import get_kitsu_grant, invalidate_kitsu_cache

logger = get_logger("catalog")


def _resolve_user_cache_uids(user_id: str) -> list[str]:
    """Resolve all known user ID aliases (uid, manifest_token) for cache lookups."""
    if not user_id:
        return []
    uids = {str(user_id)}
    try:
        from .users import get_user

        user = get_user(str(user_id))
        if user:
            if user.get("uid"):
                uids.add(str(user["uid"]))
            if user.get("manifest_token"):
                uids.add(str(user["manifest_token"]))
    except Exception as e:
        logger.warning("Error resolving user cache uids: %s", type(e).__name__)
    return list(uids)


def invalidate_user_watchlist_cache(user_id: str):
    """Delete all cached watchlist documents for a specific user, including manifest_token aliases."""
    try:
        uids = _resolve_user_cache_uids(user_id)
        if not uids:
            return
        db.get_collection("user_watchlist_cache").delete_many({"uid": {"$in": uids}})
        db.get_collection("user_anime_status_cache").delete_many({"uid": {"$in": uids}})
        db.get_collection("tracker_compare_cache").delete_many({"uid": {"$in": uids}})
        logger.info("Invalidated user watchlist cache")
    except Exception as e:
        logger.error("Failed to invalidate watchlist cache: %s", type(e).__name__)


def drop_outdated_duplicates(collection: dict, outdated: list[dict]) -> dict:
    """An AniList list without the entries it holds a newer copy of; one updated since that check stays."""
    if not outdated:
        return collection
    checked = {item["id"]: item["updatedAt"] for item in outdated}

    def is_current(entry) -> bool:
        if not isinstance(entry, dict) or entry.get("id") not in checked:
            return True
        return (entry.get("updatedAt") or 0) > checked[entry["id"]]

    return {
        **collection,
        "lists": [
            {**row, "entries": [entry for entry in row.get("entries") or [] if is_current(entry)]}
            for row in collection.get("lists") or []
        ],
    }


def _resolve_canonical_tracker_data(tracker_entries: list[dict]) -> dict:
    """Resolve canonical total_episodes, clamped watch progress, status, and score across multiple trackers.

    Rules:
    1. Majority Vote (2+ agree on total_episodes > 0): that count wins.
    2. Tie or Three-Way Disagreement:
       - Prefer any tracker marked 'completed' or 'finished'.
       - If statuses equal or inconclusive, fall back to tracker priority: MAL > AniList > Simkl > Kitsu.
    3. Single Tracker: use its total_episodes directly.
    4. Zero / None: return total_episodes=None and do not clamp progress to 0.
    5. Progress Clamping: clamped_progress = min(raw_progress, canonical_total_episodes) if canonical_total_episodes > 0.
    6. Status: 'completed' if any tracker is completed or clamped_progress >= canonical_total_episodes.
    """
    if not tracker_entries:
        return {"status": None, "progress": 0, "total_episodes": None, "score": 0}

    tracker_prio = {"mal": 0, "anilist": 1, "simkl": 2, "kitsu": 3}

    # 1. Total episodes resolution
    valid_ep_entries = [e for e in tracker_entries if (e.get("total_episodes") or 0) > 0]
    canonical_total = None

    if len(valid_ep_entries) == 1:
        canonical_total = valid_ep_entries[0]["total_episodes"]
    elif len(valid_ep_entries) > 1:
        counts = [e["total_episodes"] for e in valid_ep_entries]
        from collections import Counter

        freq = Counter(counts).most_common()
        if len(freq) == 1 or freq[0][1] > freq[1][1]:
            canonical_total = freq[0][0]
        else:
            # Tie or three-way disagreement
            # Tie-break 1: prefer entry with status in ["completed", "finished"]
            completed_entries = [
                e for e in valid_ep_entries if (e.get("status") or "").lower() in ["completed", "finished"]
            ]
            if completed_entries:
                completed_entries.sort(key=lambda e: tracker_prio.get(e.get("tracker"), 99))
                canonical_total = completed_entries[0]["total_episodes"]
            else:
                # Tie-break 2: tracker hierarchy MAL > AniList > Simkl
                sorted_entries = sorted(valid_ep_entries, key=lambda e: tracker_prio.get(e.get("tracker"), 99))
                canonical_total = sorted_entries[0]["total_episodes"]

    # 2. Progress resolution & clamping
    raw_progress = max((e.get("progress") or 0) for e in tracker_entries)
    if canonical_total and canonical_total > 0:
        clamped_progress = min(raw_progress, canonical_total)
    else:
        clamped_progress = raw_progress

    # 3. Status resolution
    is_completed = any(
        (e.get("status") or "").lower() in ["completed", "finished"] for e in tracker_entries
    ) or (canonical_total and canonical_total > 0 and clamped_progress >= canonical_total)

    if is_completed:
        resolved_status = "completed"
    else:
        sorted_by_prio = sorted(tracker_entries, key=lambda e: tracker_prio.get(e.get("tracker"), 99))
        resolved_status = sorted_by_prio[0].get("status") or "watching"

    # 4. Score resolution
    resolved_score = 0
    for e in sorted(tracker_entries, key=lambda e: tracker_prio.get(e.get("tracker"), 99)):
        if (e.get("score") or 0) > 0:
            resolved_score = e["score"]
            break

    return {
        "status": resolved_status,
        "progress": clamped_progress,
        "total_episodes": canonical_total,
        "score": resolved_score,
    }


def get_user_watch_progress(
    user_id: str, mal_id: str | None = None, anilist_id: str | None = None, simkl_id: str | None = None,
    *, kitsu_id: str | None = None,
) -> int:
    """Find the user's maximum watch progress across cached watchlists, clamped to canonical episode count."""
    status_info = get_user_anime_meta_status(
        user_id, mal_id=mal_id, anilist_id=anilist_id, simkl_id=simkl_id, kitsu_id=kitsu_id,
    )
    if status_info:
        return status_info.get("progress") or 0
    return 0


def kitsu_entry_status(entry: dict) -> dict:
    return {
        "tracker": "kitsu",
        "status": "repeating" if entry.get("reconsuming") else entry.get("status"),
        "progress": entry.get("progress") or 0,
        "total_episodes": (entry.get("anime") or {}).get("episodeCount") or 0,
        "score": (entry.get("ratingTwenty") or 0) / 2,
    }


def save_kitsu_anime_status(user: dict, kitsu_id: str, entry: dict) -> bool:
    link_id = user["kitsu_link_id"]
    grant = get_kitsu_grant(user, {"token_expired": 1})
    if grant is None or grant.get("token_expired"):
        return False
    key = {"uid": user["uid"], "kitsu_link_id": link_id, "kitsu_id": str(kitsu_id), "tracker": "kitsu"}
    now = datetime.now(UTC).replace(tzinfo=None)
    db.get_collection("user_anime_status_cache").update_one(
        key, {"$set": {**key, **kitsu_entry_status(entry), "expires_at": now + timedelta(minutes=15)}}, upsert=True,
    )
    return True


def get_user_anime_meta_status(
    user_id: str, mal_id: str | None = None, anilist_id: str | None = None, simkl_id: str | None = None,
    *, kitsu_id: str | None = None,
) -> dict | None:
    """Find the user's watch status, progress, total_episodes, and personal score across cached watchlists."""
    if not user_id:
        return None

    try:
        uids = _resolve_user_cache_uids(user_id)
        if not uids:
            return None

        mal_str = str(mal_id) if mal_id else None
        anilist_str = str(anilist_id) if anilist_id else None
        simkl_str = str(simkl_id) if simkl_id else None

        # 1. First check dedicated on-demand single-item cache
        meta_col = db.get_collection("user_anime_status_cache")
        query_or = []
        if mal_str:
            query_or.append({"mal_id": mal_str})
        if anilist_str:
            query_or.append({"anilist_id": anilist_str})
        if simkl_str:
            query_or.append({"simkl_id": simkl_str})

        kitsu_link_id = None
        if kitsu_id:
            from .users import get_user

            user = get_user(user_id)
            if user and user.get("kitsu_enabled", True):
                grant = get_kitsu_grant(user, {"link_id": 1, "token_expired": 1})
                if grant and not grant.get("token_expired"):
                    kitsu_link_id = grant["link_id"]

        if query_or:
            cached_meta = meta_col.find_one({
                "uid": {"$in": uids}, "$or": query_or, "tracker": {"$ne": "kitsu"},
            })
            if cached_meta and isinstance(cached_meta, dict) and cached_meta.get("status"):
                score = cached_meta.get("score") or 0
                if isinstance(score, (int, float)) and score > 10:
                    score = round(score / 10.0, 1)
                total_ep = cached_meta.get("total_episodes")
                if total_ep is not None and int(total_ep) <= 0:
                    total_ep = None
                elif total_ep is not None:
                    total_ep = int(total_ep)
                prog = cached_meta.get("progress") or 0
                if total_ep and total_ep > 0:
                    prog = min(prog, total_ep)
                return {
                    "status": cached_meta.get("status"),
                    "progress": prog,
                    "total_episodes": total_ep,
                    "score": score,
                }

        # 2. Check full-list catalog watchlist cache
        cache_col = db.get_collection("user_watchlist_cache")
        docs = list(cache_col.find({"uid": {"$in": uids}}))

        outdated = [
            item for doc in docs if doc.get("tracker") == "anilist" and doc.get("status") == "DUPLICATES"
            for item in doc.get("data") or []
        ]

        tracker_entries = []
        if kitsu_link_id:
            cached_kitsu = meta_col.find_one({
                "uid": {"$in": uids}, "tracker": "kitsu", "kitsu_link_id": kitsu_link_id,
                "kitsu_id": str(kitsu_id), "expires_at": {"$gt": datetime.now(UTC).replace(tzinfo=None)},
            })
            if cached_kitsu:
                tracker_entries.append(cached_kitsu)

        for doc in docs:
            tracker = doc.get("tracker")
            data = doc.get("data")
            if not data:
                continue

            if tracker == "mal":
                for item in data:
                    node = item.get("node") or {}
                    nid = str(node.get("id") or "")
                    if nid and mal_str and nid == mal_str:
                        status_obj = node.get("my_list_status") or {}
                        status = (status_obj.get("status") or "").lower()
                        progress = status_obj.get("num_episodes_watched") or 0
                        total_eps = node.get("num_episodes") or 0
                        score = status_obj.get("score") or 0
                        tracker_entries.append({
                            "tracker": "mal",
                            "status": status,
                            "progress": progress,
                            "total_episodes": total_eps,
                            "score": score,
                        })
                        break

            elif tracker == "anilist":
                # Favourites and custom-list caches hold plain lists without the user's status or progress.
                if not isinstance(data, dict):
                    continue
                lists = drop_outdated_duplicates(data, outdated).get("lists") or []
                item_found = False
                for lst in lists:
                    entries = lst.get("entries") or []
                    for entry in entries:
                        media = entry.get("media") or {}
                        al_id = str(media.get("id") or "")
                        al_mal_id = str(media.get("idMal") or "")
                        if (anilist_str and al_id == anilist_str) or (mal_str and al_mal_id == mal_str):
                            status = (entry.get("status") or "").lower()
                            progress = entry.get("progress") or 0
                            total_eps = media.get("episodes") or 0
                            raw_score = entry.get("score") or 0
                            score = round(raw_score / 10.0, 1) if raw_score > 10 else raw_score
                            tracker_entries.append({
                                "tracker": "anilist",
                                "status": status,
                                "progress": progress,
                                "total_episodes": total_eps,
                                "score": score,
                            })
                            item_found = True
                            break
                    if item_found:
                        break

            elif tracker == "kitsu" and kitsu_link_id and doc.get("kitsu_link_id") == kitsu_link_id:
                # A favourite is not a library entry: it has no status or progress.
                if not cached_kitsu and doc.get("status") != "favourites":
                    entry = next((item for item in data if item.get("kitsu_id") == str(kitsu_id)), None)
                    if entry:
                        tracker_entries.append(kitsu_entry_status(entry))

            elif tracker == "simkl":
                for item in data:
                    show_obj = item.get("show") or item.get("anime") or item
                    ids = show_obj.get("ids") or {}
                    s_mal = str(ids.get("mal") or "")
                    s_al = str(ids.get("anilist") or "")
                    s_simkl = str(ids.get("simkl") or "")

                    match = False
                    if mal_str and s_mal and s_mal == mal_str:
                        match = True
                    elif anilist_str and s_al and s_al == anilist_str:
                        match = True
                    elif simkl_str and s_simkl and s_simkl == simkl_str:
                        match = True

                    if match:
                        status = (item.get("status") or item.get("list") or "").lower()
                        if status == "notinteresting":
                            status = "dropped"
                        progress = item.get("watched_episodes_count") or item.get("episodes_watched") or item.get("progress") or 0
                        total_eps = (
                            item.get("total_episodes_count")
                            or show_obj.get("total_episodes_count")
                            or show_obj.get("episodes_count")
                            or show_obj.get("num_episodes")
                            or show_obj.get("episodes")
                            or 0
                        )
                        score = item.get("user_rating") or item.get("score") or 0
                        tracker_entries.append({
                            "tracker": "simkl",
                            "status": status,
                            "progress": progress,
                            "total_episodes": total_eps,
                            "score": score,
                        })
                        break

        if tracker_entries:
            return _resolve_canonical_tracker_data(tracker_entries)

    except Exception as e:
        logger.error("Failed to query anime meta status: %s", type(e).__name__)

    return None


def save_user_anime_meta_status(
    user_id: str,
    status: str,
    progress: int,
    total_episodes: int,
    score: float | int,
    mal_id: str | None = None,
    anilist_id: str | None = None,
    simkl_id: str | None = None,
    tracker: str | None = None,
):
    """Save an on-demand tracker lookup result to the dedicated user_anime_status_cache collection."""
    if not user_id:
        return
    from .users import get_user

    user = get_user(user_id)
    if not user:
        return
    canonical_uid = str(user["uid"])

    now = datetime.now(UTC).replace(tzinfo=None)
    meta_col = db.get_collection("user_anime_status_cache")

    norm_score = float(score) if score else 0.0
    if norm_score > 10:
        norm_score = round(norm_score / 10.0, 1)

    doc = {
        "uid": canonical_uid,
        "status": (status or "").lower(),
        "progress": int(progress or 0),
        "total_episodes": int(total_episodes or 0),
        "score": norm_score,
        "tracker": tracker,
        "fetched_at": now,
        "expires_at": now + timedelta(hours=24),
    }
    if mal_id:
        doc["mal_id"] = str(mal_id)
    if anilist_id:
        doc["anilist_id"] = str(anilist_id)
    if simkl_id:
        doc["simkl_id"] = str(simkl_id)

    or_clauses = []
    if mal_id:
        or_clauses.append({"mal_id": str(mal_id)})
    if anilist_id:
        or_clauses.append({"anilist_id": str(anilist_id)})
    if simkl_id:
        or_clauses.append({"simkl_id": str(simkl_id)})

    if not or_clauses:
        return

    query_filter = {"uid": canonical_uid, "tracker": {"$ne": "kitsu"}, "$or": or_clauses}

    try:
        meta_col.update_one(query_filter, {"$set": doc}, upsert=True)
    except Exception as e:
        logger.error("Failed to save user_anime_status_cache: %s", type(e).__name__)


def update_user_watchlist_cache_progress(
    user_id: str,
    episode: int,
    mal_id: str | None = None,
    anilist_id: str | None = None,
    simkl_id: str | None = None,
    *,
    trackers: set[str] | None = None,
    kitsu_id: str | None = None,
    kitsu_link_id: str | None = None,
):
    """Update cached progress after a scrobble, scoped to the supplied trackers when present."""
    uids = _resolve_user_cache_uids(user_id)
    if not uids:
        return
    if kitsu_id and kitsu_link_id and trackers and "kitsu" in trackers:
        for uid in uids:
            invalidate_kitsu_cache(uid, kitsu_link_id, kitsu_id)
        trackers = trackers - {"kitsu"}
        if not trackers:
            return
    try:
        cache_query = {"uid": {"$in": uids}, "tracker": {"$ne": "kitsu"}}
        if trackers is not None:
            cache_query["tracker"] = {"$in": sorted(trackers)}
        cache_col = db.get_collection("user_watchlist_cache")
        docs = list(cache_col.find(cache_query))

        mal_str = str(mal_id) if mal_id else None
        anilist_str = str(anilist_id) if anilist_id else None
        simkl_str = str(simkl_id) if simkl_id else None

        for doc in docs:
            tracker = doc.get("tracker")
            data = doc.get("data")
            status = doc.get("status")
            if not data:
                continue

            updated = False
            item_found = False

            if tracker == "mal":
                for item in data:
                    node = item.get("node") or {}
                    nid = str(node.get("id") or "")
                    if nid and mal_str and nid == mal_str:
                        item_found = True
                        status_obj = node.get("my_list_status") or {}
                        current_prog = status_obj.get("num_episodes_watched") or 0
                        if current_prog != episode:
                            status_obj["num_episodes_watched"] = episode
                            node["my_list_status"] = status_obj
                            item["node"] = node
                            updated = True
                        break

            elif tracker == "anilist":
                if not isinstance(data, dict):  # favourites / custom lists
                    continue
                lists = data.get("lists") or []
                for lst in lists:
                    entries = lst.get("entries") or []
                    for entry in entries:
                        media = entry.get("media") or {}
                        al_id = str(media.get("id") or "")
                        al_mal_id = str(media.get("idMal") or "")
                        if (anilist_str and al_id == anilist_str) or (mal_str and al_mal_id == mal_str):
                            item_found = True
                            current_prog = entry.get("progress") or 0
                            if current_prog != episode:
                                entry["progress"] = episode
                                updated = True
                            break
                    if item_found:
                        break

            elif tracker == "simkl":
                for item in data:
                    show_obj = item.get("show") or item.get("anime") or item
                    ids = show_obj.get("ids") or {}
                    s_mal = str(ids.get("mal") or "")
                    s_al = str(ids.get("anilist") or "")
                    s_simkl = str(ids.get("simkl") or "")

                    match = False
                    if mal_str and s_mal and s_mal == mal_str:
                        match = True
                    elif anilist_str and s_al and s_al == anilist_str:
                        match = True
                    elif simkl_str and s_simkl and s_simkl == simkl_str:
                        match = True

                    if match:
                        item_found = True
                        for key in ["watched_episodes_count", "episodes_watched", "progress"]:
                            if key in item:
                                if item[key] != episode:
                                    item[key] = episode
                                    updated = True
                        if not updated:
                            item["watched_episodes_count"] = episode
                            updated = True
                        break

            if status == "watching":
                if updated:
                    cache_col.update_one({"_id": doc["_id"]}, {"$set": {"data": data}})
                    logger.debug("Updated watching watchlist cache in-place, tracker %s, show %s to ep %s", tracker, mal_str or anilist_str or simkl_str, episode)
            else:
                # If an item was found in a non-watching list (e.g. plan_to_watch, on_hold, dropped),
                # it has transitioned to watching. Invalidate this cache document so it refetches clean.
                if item_found:
                    cache_col.delete_one({"_id": doc["_id"]})
                    logger.debug("Show %s transitioned to watching; invalidated stale %s cache, tracker %s.", mal_str or anilist_str or simkl_str, status, tracker)

        # Also update single-item on-demand cache if present
        meta_subquery = []
        if mal_str:
            meta_subquery.append({"mal_id": mal_str})
        if anilist_str:
            meta_subquery.append({"anilist_id": anilist_str})
        if simkl_str:
            meta_subquery.append({"simkl_id": simkl_str})
        if meta_subquery:
            db.get_collection("user_anime_status_cache").update_many(
                {
                    **cache_query,
                    "$or": meta_subquery,
                    "status": {"$nin": ["completed", "dropped"]},
                },
                {"$set": {"progress": episode}},
            )

    except Exception as e:
        logger.error("Failed to update watchlist cache progress: %s", type(e).__name__)
