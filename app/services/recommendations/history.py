from datetime import UTC, datetime

import httpx

from app.api import anilist as anilist_api
from app.api import kitsu as kitsu_api
from app.api import mal as mal_api
from app.lib.log import get_logger
from app.services.db import (
    db,
    handle_invalid_anilist_token,
    is_anilist_in_cooldown,
    reset_anilist_error_counter,
    update_user_fields,
)
from app.services.db.kitsu_grants import get_kitsu_grant
from app.services.db.playback_grants import PROVIDERS
from app.services.db.watchlist import _resolve_canonical_tracker_data
from app.services.kitsu_user_auth import call_with_kitsu_token
from app.services.recommendations import playback_history
from app.services.recommendations.utils import normalize_title, normalize_user_status

logger = get_logger("recs")
ID_FIELDS = ("mal_id", "anilist_id", "kitsu_id", "simkl_id")
OWN_ID_FIELD = {"mal": "mal_id", "anilist": "anilist_id", "kitsu": "kitsu_id", "simkl": "simkl_id"}
_ID_LABELS = {"mal_id": "MAL", "anilist_id": "AniList", "kitsu_id": "Kitsu", "simkl_id": "Simkl"}
MIN_DATE = datetime.min.replace(tzinfo=UTC)
MAL_PAGE_SIZE = 1000
# Only a guard against a paging loop; real lists end long before. A cap below a list's size marks
# history incomplete, which blocks new theme rows and slot rotation for that user.
MAL_FETCH_CAP = 50000


class HistoryShows(dict):
    """Merged rows and whether absence is meaningful in this snapshot."""

    def __init__(self):
        super().__init__()
        self.complete = True
        # A source could not be read at all (unlike a capped or partial list).
        self.failed = False
        self.simkl_paused_until: float | None = None
        self.conflicts: list[dict] = []


def _date(value) -> datetime | None:
    try:
        if isinstance(value, datetime):
            return value.astimezone(UTC) if value.tzinfo else value.replace(tzinfo=UTC)
        if isinstance(value, dict):
            return datetime(value["year"], value["month"], value["day"], tzinfo=UTC)
        if isinstance(value, (int, float)) and value > 0:
            return datetime.fromtimestamp(value, UTC)
        if isinstance(value, str) and value:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            return parsed.astimezone(UTC) if parsed.tzinfo else parsed.replace(tzinfo=UTC)
    except (KeyError, OverflowError, OSError, TypeError, ValueError):
        pass
    return None


def _int(value) -> int | None:
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError, OverflowError):
        return None


def _id(value) -> str | None:
    parsed = _int(value) if str(value or "").isdigit() and len(str(value)) <= 12 else None
    return str(parsed) if parsed else None


def _first(*values):
    return next((value for value in values if value is not None), None)


def _latest(*values):
    return max((value for value in values if value is not None), default=None)


def _show(title, aliases, ids, status, rating, genres=(), **fields):
    ids = {field: _id(ids.get(field)) for field in ID_FIELDS}
    status_date = fields.get("updated_at") or fields.get("completed_at")
    return {
        **ids,
        "title": title or "Unknown Title",
        "all_titles": list(dict.fromkeys(name for name in (title, *aliases) if isinstance(name, str) and name)),
        "status": normalize_user_status(status),
        "rating": rating or 0,
        "genres": [genre for genre in genres if genre],
        "updated_at": None,
        "completed_at": None,
        "progress": None,
        "repeat": None,
        "episodes": None,
        "_status_at": status_date,
        **fields,
    }


async def _mal_history(user: dict, shows: HistoryShows):
    from app.services.db.tokens import get_or_refresh_mal_token

    # A rebuild may be the only MAL call in a while, so refresh an expiring token first.
    token = (await get_or_refresh_mal_token(str(user["uid"])) if user.get("uid") else None) or user["mal_access_token"]
    seen = set()
    for offset in range(0, MAL_FETCH_CAP, MAL_PAGE_SIZE):
        response = await mal_api.get_user_anime_list(token, limit=MAL_PAGE_SIZE, offset=offset)
        items = response.get("data")
        if not isinstance(items, list):
            shows.complete = False
            break
        for item in items:
            media_id = _id((item.get("node") or {}).get("id"))
            if media_id and media_id not in seen:
                seen.add(media_id)
                yield item
        if not (response.get("paging") or {}).get("next"):
            break
    else:
        shows.complete = False


def _mal_show(item: dict, language: str) -> dict:
    node = item["node"]
    titles = node.get("alternative_titles") or {}
    title = titles.get({"english": "en", "japanese": "ja"}.get(language)) or node.get("title")
    status = item.get("list_status") or node.get("my_list_status") or {}
    return _show(
        title,
        [node.get("title"), titles.get("en"), titles.get("ja"), *(titles.get("synonyms") or [])],
        {"mal_id": node.get("id")},
        status.get("status"),
        status.get("score"),
        [genre.get("name") for genre in node.get("genres") or []],
        updated_at=_date(status.get("updated_at")),
        completed_at=_date(status.get("finish_date")),
        progress=_int(status.get("num_episodes_watched")),
        repeat=_int(status.get("num_times_rewatched")),
        episodes=_int(node.get("num_episodes")),
        is_adult=node.get("nsfw") == "black",
    )


def _anilist_show(entry: dict, language: str) -> dict:
    media = entry.get("media") or {}
    titles = media.get("title") or {}
    preferred = {"english": "english", "japanese": "native"}.get(language, "romaji")
    title = titles.get(preferred) or titles.get("romaji") or titles.get("english") or titles.get("userPreferred")
    rating = entry.get("recommendationScore")
    if rating is None:
        rating = entry.get("score") or 0
        rating = rating / 10 if rating > 10 else rating
    return _show(
        title,
        [*titles.values(), *(media.get("synonyms") or [])],
        {"anilist_id": media.get("id"), "mal_id": media.get("idMal")},
        entry.get("status"),
        rating,
        media.get("genres") or [],
        updated_at=_date(entry.get("updatedAt")),
        completed_at=_date(entry.get("completedAt")),
        progress=_int(entry.get("progress")),
        repeat=_int(entry.get("repeat")),
        episodes=_int(media.get("episodes")),
        is_adult=media.get("isAdult") is True,
    )


def _simkl_show(item: dict) -> dict:
    media = item.get("show") or item.get("anime") or item
    ids = media.get("ids") or {}
    aliases = [media.get(name) for name in ("title_romaji", "title_en", "english_title", "en_title")]
    return _show(
        media.get("title"),
        aliases,
        {field: ids.get(field.removesuffix("_id")) for field in ID_FIELDS},
        item.get("list") or item.get("status"),
        item.get("user_rating"),
        media.get("genres") or [],
        updated_at=_date(item.get("last_watched_at")),
        progress=_int(_first(item.get("watched_episodes_count"), item.get("episodes_watched"), item.get("progress"))),
        episodes=_int(_first(item.get("total_episodes_count"), item.get("episodes_total"))),
    )


def _kitsu_show(entry: dict, language: str) -> dict:
    media = entry.get("anime") or {}
    titles = media.get("titles") or {}
    preferred = {"english": "en", "japanese": "ja_jp"}.get(language, "en_jp")
    title = titles.get(preferred) or media.get("canonicalTitle") or titles.get("en_jp")
    return _show(
        title,
        [media.get("canonicalTitle"), *titles.values()],
        {"kitsu_id": entry.get("kitsu_id")},
        entry.get("status"),
        (_int(entry.get("ratingTwenty")) or 0) / 2,
        updated_at=_latest(_date(entry.get("progressedAt")), _date(entry.get("updatedAt"))),
        completed_at=_date(entry.get("finishedAt")),
        progress=_int(entry.get("progress")),
        repeat=_int(entry.get("reconsumeCount")),
        episodes=_int(media.get("episodeCount")),
        is_adult=bool(media.get("nsfw")) or media.get("ageRating") == "R18",
    )


def _mapping_index(rows: list[dict], *, strict: bool = False) -> dict[tuple[str, str], dict]:
    query = []
    for field in ID_FIELDS:
        ids = {row[field] for row in rows if row.get(field)}
        if ids:
            query.append({field: {"$in": [*ids, *(int(value) for value in ids)]}})
    if not query:
        return {}
    index = {}
    conflicts = set()
    try:
        for collection in (db.fribb_mappings, db.get_collection("id_cache")):
            for doc in collection.find({"$or": query}):
                if doc.get("is_fallback"):
                    continue
                mapping = {field: value for field in ID_FIELDS if (value := _id(doc.get(field)))}
                for field, value in mapping.items():
                    aliases = index.setdefault((field, value), {})
                    for name, item in mapping.items():
                        if strict and name in aliases and aliases[name] != item:
                            conflicts.add((field, value))
                        aliases.setdefault(name, item)
    except Exception as error:
        if strict:
            raise
        logger.warning("Could not load recommendation mappings: %s", type(error).__name__)
    for conflict in conflicts:
        index[conflict] = {}
    if conflicts:
        for aliases in index.values():
            for field, value in tuple(aliases.items()):
                if (field, value) in conflicts:
                    del aliases[field]
    return index


def _merge_show(target: dict, show: dict) -> None:
    if bool(target.get("playback_only")) != bool(show.get("playback_only")):
        preferred, playback = (show, target) if target.get("playback_only") else (target, show)
        aliases = list(dict.fromkeys(preferred["all_titles"] + playback["all_titles"]))
        fields = {field: preferred.get(field) or playback.get(field) for field in ID_FIELDS}
        title = preferred["title"] if preferred["title"] != "Unknown Title" else playback["title"]
        adult = bool(preferred.get("is_adult") or playback.get("is_adult"))
        target.update(preferred, **fields, all_titles=aliases, title=title, is_adult=adult)
        target.pop("playback_only", None)
        return
    for field in ID_FIELDS:
        target[field] = target.get(field) or show.get(field)
    if show.get("kitsu_attributes"):
        target["kitsu_attributes"] = show["kitsu_attributes"]
    if target["title"] == "Unknown Title":
        target["title"] = show["title"]
    for field in ("all_titles", "genres"):
        target[field] = list(dict.fromkeys(target[field] + show[field]))
    target["rating"] = max(target["rating"], show["rating"])
    target["is_adult"] = bool(target.get("is_adult") or show.get("is_adult"))
    old_status, new_status = target["status"], show["status"]
    old_date, new_date = target["_status_at"] or MIN_DATE, show["_status_at"] or MIN_DATE
    if old_status == new_status:
        target["_status_at"] = _latest(target["_status_at"], show["_status_at"])
    elif "dropped" in (old_status, new_status) and old_date != new_date:
        if new_date > old_date:
            target["status"], target["_status_at"] = new_status, show["_status_at"]
            target["progress"] = show["progress"]
    elif new_status == "completed" or (old_status == "planning" and new_status != "planning"):
        target["status"], target["_status_at"] = new_status, show["_status_at"]
    if target["status"] != "dropped" or new_status == "dropped":
        target["progress"] = _latest(target["progress"], show["progress"])
    for field in ("updated_at", "completed_at", "repeat", "episodes"):
        target[field] = _latest(target[field], show[field])


def _owners_agree(clashing: dict, own: dict, rows: list) -> bool:
    """True when each clashing ID has one owning tracker's value and those owners' entries point at each other.

    Simkl files every season under one show, so its MAL/AniList IDs can name another season. When MAL's own
    entry and AniList's own entry agree, that's noise, not two different shows merged together.
    """
    if not clashing or any(len(own.get(field, ())) != 1 for field in clashing):
        return False
    resolved = {field: next(iter(own[field])) for field in clashing}
    for _tracker, row_own, direct in rows:
        if not any(field in clashing for field in row_own):
            continue
        if any(direct.get(field) not in (None, value) for field, value in resolved.items()):
            return False
    return True


def _merge_rows(rows: list[dict], merged: HistoryShows, *, tracker_totals: bool = False) -> None:
    mapping = _mapping_index(rows, strict=True) if tracker_totals else _mapping_index(rows)
    groups = {}
    tracker_entries = {}
    group_sources = {}
    group_rows = {}
    indexed = {}
    for row in rows:
        if tracker_totals:
            row_direct = {field: row[field] for field in ID_FIELDS if row.get(field)}
            own_field = OWN_ID_FIELD.get(row.get("_tracker"))
            row_own = {own_field: row[own_field]} if own_field and row.get(own_field) else {}
        for field in ID_FIELDS:
            for key, value in mapping.get((field, row.get(field)), {}).items():
                row[key] = row.get(key) or value
        aliases = [(field, row[field]) for field in ID_FIELDS if row.get(field)]
        if not aliases:
            continue
        matches = sorted({indexed[alias] for alias in aliases if alias in indexed})
        if not matches:
            group = len(indexed)
            groups[group] = (row, set(aliases))
            if tracker_totals:
                tracker_entries[group] = []
                group_sources[group] = {
                    "own": {f: {v} for f, v in row_own.items()},
                    "direct": {f: {v} for f, v in row_direct.items()},
                }
                group_rows[group] = [(row["_tracker"], row_own, row_direct)]
        else:
            group, *duplicates = matches
            target, group_aliases = groups[group]
            group_aliases.update(aliases)
            if tracker_totals:
                sources = group_sources[group]
                for f, v in row_own.items():
                    sources["own"].setdefault(f, set()).add(v)
                for f, v in row_direct.items():
                    sources["direct"].setdefault(f, set()).add(v)
                group_rows[group].append((row["_tracker"], row_own, row_direct))
        if tracker_totals:
            tracker_entries[group].append({
                "tracker": row["_tracker"], "total_episodes": row["episodes"],
                "status": row["status"], "progress": row["progress"], "date": row["_status_at"] or MIN_DATE,
            })
        if matches:
            _merge_show(target, row)
            for duplicate in duplicates:
                former, former_aliases = groups.pop(duplicate)
                group_aliases.update(former_aliases)
                _merge_show(target, former)
                if tracker_totals:
                    tracker_entries[group].extend(tracker_entries.pop(duplicate))
                    dup_sources = group_sources.pop(duplicate)
                    for bucket_name in ("own", "direct"):
                        for f, vals in dup_sources[bucket_name].items():
                            group_sources[group][bucket_name].setdefault(f, set()).update(vals)
                    group_rows[group].extend(group_rows.pop(duplicate))
            aliases = group_aliases
        indexed.update(dict.fromkeys(aliases, group))

    for group, (row, aliases) in groups.items():
        if tracker_totals:
            if len(aliases) != len({field for field, _ in aliases}):
                sources = group_sources[group]
                clashing = {
                    field: sorted({val for f, val in aliases if f == field})
                    for field in ID_FIELDS
                    if len({val for f, val in aliases if f == field}) > 1
                }
                unresolved = {}
                owners_agree = _owners_agree(clashing, sources["own"], group_rows[group])
                for field, vals in clashing.items():
                    own = sources["own"].get(field, set())
                    direct = sources["direct"].get(field, set())
                    if len(own) == 1 and (direct == own or len(clashing) == 1 or owners_agree):
                        # A tracker's ID for its own entry beats the mapping table and other trackers' guesses
                        # (e.g. Simkl listing an older Kitsu ID). Several clashing fields mean two shows were merged.
                        row[field] = next(iter(own))
                    else:
                        unresolved[field] = vals
                if unresolved:
                    ids_text = ", ".join(
                        f"{_ID_LABELS.get(field, field)} {'/'.join(vals)}" for field, vals in unresolved.items()
                    )
                    merged.conflicts.append({
                        "title": row.get("title") or "Unknown Title",
                        "conflicts": unresolved,
                        "ids_text": ids_text,
                    })
                    continue
            # A tracker that pointed this show at another entry (Simkl's one-show-for-all-seasons IDs)
            # doesn't get a say in its progress.
            outliers = {
                tracker for tracker, _own, direct in group_rows[group]
                if any(field in direct and direct[field] != row.get(field) for field in clashing)
            } if len(aliases) != len({field for field, _ in aliases}) else set()
            latest = {}
            for entry in sorted(tracker_entries[group], key=lambda entry: entry["date"]):
                if entry["tracker"] in outliers:
                    continue
                latest[entry["tracker"]] = entry
            canonical = _resolve_canonical_tracker_data(list(latest.values()))
            row["canonical_episodes"] = canonical["total_episodes"]
            row["tracker_completed"] = canonical["status"] == "completed"
            row["progress"] = min(row["progress"] or 0, canonical["progress"])
        row.pop("_status_at", None)
        key = row["mal_id"] or next(
            prefix + row[field]
            for prefix, field in zip(("al_", "kitsu_", "simkl_"), ID_FIELDS[1:], strict=True)
            if row[field]
        )
        merged[key] = row


async def _fetch_tracker_rows(user: dict, user_id: str, *, for_watched: bool = False):
    rows = []
    merged = HistoryShows()
    language = (user.get("title_language") or "english").lower()

    def add(tracker, row, **metadata):
        if for_watched:
            row.update(_tracker=tracker, **metadata)
        rows.append(row)

    if user.get("mal_access_token") and user.get("mal_enabled", True):
        try:
            async for item in _mal_history(user, merged):
                add("mal", _mal_show(item, language))
        except Exception as error:
            merged.complete = False
            merged.failed = True
            logger.warning("MAL recommendation history incomplete: %s", type(error).__name__)

    if user.get("anilist_token") and user.get("anilist_enabled", True) and is_anilist_in_cooldown(user):
        merged.complete = False
    elif user.get("anilist_token") and user.get("anilist_enabled", True):
        try:
            token = user["anilist_token"]
            aid = user.get("anilist_id")
            if not aid:
                aid = (await anilist_api.get_viewer(token))["id"]
                update_user_fields(user_id, {"anilist_id": str(aid)})
            collection = await anilist_api.get_user_anime_list(token, user_id=int(aid))
            reset_anilist_error_counter(user_id, expected_token=token)
            lists = collection.get("lists")
            merged.complete &= isinstance(lists, list) and not collection.get("hasNextChunk", False)
            entries = [entry for group in (lists or []) for entry in (group.get("entries") or []) if entry]
            for entry in entries:
                add("anilist", _anilist_show(entry, language))
        except anilist_api.AnilistRecommendationDeferred:
            raise
        except httpx.HTTPStatusError as error:
            if error.response.status_code == 429:
                raise anilist_api.AnilistRecommendationDeferred("AniList list rate limited") from error
            merged.complete = False
            merged.failed = True
            logger.warning("AniList recommendation history incomplete: HTTP %d", error.response.status_code)
        except anilist_api.AnilistTokenInvalidError:
            merged.complete = False
            handle_invalid_anilist_token(user_id, expected_token=token)
        except Exception as error:
            merged.complete = False
            merged.failed = True
            logger.warning("AniList recommendation history incomplete: %s", type(error).__name__)

    if user.get("simkl_access_token") and user.get("simkl_enabled", True):
        was_complete = merged.complete
        try:
            from app.services.simkl_library import (
                CATALOG_FRESH_FOR,
                SYNC_FRESH_FOR as _SIMKL_SYNC_FRESH_FOR,
                SimklLibraryRateLimitError,
                get_simkl_library,
            )

            items = await get_simkl_library(
                user_id,
                user["simkl_access_token"],
                count_strikes=False,
                # Watched sync keeps the exact 1-minute check and may spend the budget kept for sync.
                max_age=_SIMKL_SYNC_FRESH_FOR if for_watched else CATALOG_FRESH_FOR,
                respect_budget=not for_watched,
            )
            for item in items:
                if isinstance(item, dict):
                    add("simkl", _simkl_show(item))
        except SimklLibraryRateLimitError:
            from app.services.db.tokens import simkl_pause_until

            merged.complete = False
            merged.failed = True
            pause_until = simkl_pause_until(user_id)
            if was_complete and pause_until is not None:
                merged.simkl_paused_until = pause_until
            logger.warning("Simkl recommendation history incomplete: SimklLibraryRateLimitError")
        except Exception as error:
            merged.complete = False
            merged.failed = True
            logger.warning("Simkl recommendation history incomplete: %s", type(error).__name__)

    if user.get("kitsu_enabled", True) and user.get("kitsu_link_id") and user.get("kitsu_user_id"):
        grant = get_kitsu_grant(user, {"link_id": 1, "token_expired": 1})
        if not grant or grant.get("token_expired"):
            merged.complete = False
            merged.simkl_paused_until = None
        else:
            try:
                library = await call_with_kitsu_token(
                    user_id,
                    lambda token: kitsu_api.get_library(token, str(user["kitsu_user_id"])),
                    link_id=grant["link_id"],
                    count_strikes=False,
                )
                if get_kitsu_grant(user, {"link_id": 1}):
                    for entry in library.entries:
                        add("kitsu", _kitsu_show(entry, language), kitsu_attributes=entry.get("anime"))
                    merged.complete &= library.complete
                    if not library.complete:
                        merged.simkl_paused_until = None
                else:
                    merged.complete = False
                    merged.simkl_paused_until = None
            except Exception as error:
                merged.complete = False
                merged.failed = True
                merged.simkl_paused_until = None
                logger.warning("Kitsu recommendation history incomplete: %s", type(error).__name__)

    return rows, merged


async def fetch_tracker_shows(user: dict, user_id: str) -> HistoryShows:
    """Fetch and merge tracker evidence before adding any playback history."""
    from app.services.recommendations.shared_cache import AniListBudget

    budget = anilist_api.recommendation_attempt_budget.set(AniListBudget())
    try:
        rows, merged = await _fetch_tracker_rows(user, user_id, for_watched=True)
    finally:
        anilist_api.recommendation_attempt_budget.reset(budget)
    _merge_rows(rows, merged, tracker_totals=True)
    return merged


async def fetch_user_watchlist_history(user: dict, user_id: str) -> tuple[dict, set, set, set, set]:
    """Return normalized tracker history and the four watched filters."""
    rows, merged = await _fetch_tracker_rows(user, user_id)
    if not user.get("is_guest"):
        for provider in PROVIDERS:
            snapshot = await playback_history.fetch(provider, str(user.get("uid") or user_id))
            rows.extend(snapshot.rows)
            merged.complete &= snapshot.complete
    _merge_rows(rows, merged)
    watched = [{show[field] for show in merged.values() if show.get(field)} for field in ID_FIELDS[:3]]
    titles = {
        spelling
        for show in merged.values()
        for title in show["all_titles"]
        for spelling in (title.lower().strip(), normalize_title(title))
        if spelling
    }
    return merged, *watched, titles
