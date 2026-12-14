"""Normalize provider candidates before feature scoring and eligibility checks."""

import re
from math import log1p

from app.lib.anilist_covers import best_cover
from app.lib.id_resolver import bulk_resolve_to_kitsu
from app.routes.catalog.sorting.content_filters import anilist_tags
from app.services.db import get_cached_ids_by_mal_bulk
from app.services.recommendations.mal_vocab import split_mal_genres
from app.services.recommendations.profile import studio_ids
from app.services.recommendations.shared_cache import get_features
from app.services.recommendations.utils import clean_html

_CONTINUATION = re.compile(
    r"\bseason\s*\d+\b|\b\d+(st|nd|rd|th)\s+season\b|\bfinal\s+season\b|\bpart\s*(\d+|[ivx]+)\b"
    r"|\bmovie\b|\bfilm\b|\bthe\s+final\b|\s(ii|iii|iv|v|vi)\s*$|\s[2-9]\s*$|:\s*(ii|iii|iv)\b",
    re.IGNORECASE,
)
RELATION_TYPES = {"SEQUEL", "PREQUEL", "PARENT", "SIDE_STORY", "SPIN_OFF", "ALTERNATIVE", "SUMMARY", "COMPILATION"}
ANILIST_SLOT_LIMIT = 15
CANDIDATES_PER_SEED = 15


def _logged_votes(value) -> float:
    try:
        return log1p(max(0, float(value or 0)))
    except (TypeError, ValueError, OverflowError):
        return 0


def community_candidates(anilist_recs: list[dict], mal_recs: list[dict]) -> list[dict]:
    """Keep provider evidence separate until cross-provider IDs are resolved."""
    candidates = []
    for source, rows, media_key, vote_key in (
        ("anilist", anilist_recs, "mediaRecommendation", "rating"),
        ("mal", mal_recs, "node", "num_recommendations"),
    ):
        ranked = [(row.get(media_key), _logged_votes(row.get(vote_key))) for row in rows]
        maximum = max((votes for media, votes in ranked if media and media.get("id")), default=0)
        candidates.extend(
            {
                "source": source,
                "media": media,
                "votes": votes / maximum if maximum else 0,
                "anilist_id": media.get("id") if source == "anilist" else None,
                "mal_id": media.get("idMal") if source == "anilist" else media.get("id"),
            }
            for media, votes in ranked
            if media and media.get("id")
        )
    return candidates


def anime_candidate(media: dict, source: str = "anilist") -> dict:
    return {"source": source, "media": media, "anilist_id": media.get("id"), "mal_id": media.get("idMal")}


def known_mal_mappings(ids: list[int]) -> dict:
    return {
        int(mal_id): row
        for mal_id, row in get_cached_ids_by_mal_bulk([str(value) for value in ids]).items()
        if not row.get("is_fallback")
    }


def related_ids(media: dict):
    for edge in (media.get("relations") or {}).get("edges") or []:
        node = (edge or {}).get("node") or {}
        if node.get("type") == "ANIME" and node.get("id") and edge.get("relationType") in RELATION_TYPES:
            yield node["id"]


def franchise_groups(features: dict[int, dict]) -> dict[int, int]:
    parents = {key: key for key in features}

    def root(key):
        parents.setdefault(key, key)
        while key != parents[key]:
            parents[key] = parents[parents[key]]
            key = parents[key]
        return key

    for anime_id, media in features.items():
        for related in related_ids(media):
            left, right = sorted((root(anime_id), root(related)))
            parents[right] = left
    return {key: root(key) for key in parents}


def _unique_candidates(rows: list[dict]) -> list[dict]:
    merged = {}
    previous_keys = {}
    providers = {row["source"] for row in rows if row["source"] in {"anilist", "mal"}}
    for row in rows:
        primary = row["anilist_id"] or row["mal_id"]
        if not primary:
            continue
        key = ("anilist" if row["anilist_id"] else "mal", primary)
        if row["mal_id"]:
            key = previous_keys.setdefault(row["mal_id"], key)
        candidate = merged.setdefault(key, {**row, "provider_votes": {}})
        if row["anilist_id"]:
            candidate["anilist_id"] = row["anilist_id"]
        if row["mal_id"]:
            candidate["mal_id"] = row["mal_id"]
        if row["source"] == "mal":
            candidate["mal_media"] = row["media"]
        scores = candidate["provider_votes"]
        if "votes" in row:
            scores[row["source"]] = max(row["votes"], scores.get(row["source"], 0))
        if row["source"] == "seasonal":
            candidate["seasonal"] = True
    for candidate in merged.values():
        candidate["votes"] = sum(candidate["provider_votes"].values()) / max(len(providers), 1)
    return list(merged.values())


async def hydrate_candidates(groups: list[list[dict]], known_features: dict[int, dict]) -> dict[int, dict]:
    """Shortlist each group before spending batch calls on its missing features."""
    selected = [row for group in groups for row in group]
    missing_mal = list(dict.fromkeys(row["mal_id"] for row in selected if row["mal_id"]))
    mappings = known_mal_mappings(missing_mal)
    sourced = {row["mal_id"]: row["anilist_id"] for row in selected if row["mal_id"] and row["anilist_id"]}
    for row in selected:
        mal_id = row["mal_id"]
        mapping = mappings.get(mal_id, {})
        aid = row["anilist_id"] or sourced.get(mal_id) or mapping.get("anilist_id")
        row["anilist_id"] = int(aid) if aid else None
        row["kitsu_id"] = str(kid) if (kid := mapping.get("kitsu_id")) else None
    still_missing = list(dict.fromkeys(row["mal_id"] for row in selected if row["mal_id"] and not row["anilist_id"]))
    by_mal = await get_features(still_missing, by_mal=True, max_batches=1)
    known_features.update({media["id"]: media for media in by_mal.values()})
    for row in selected:
        if media := by_mal.get(row["mal_id"]):
            row["anilist_id"] = media["id"]
    unresolved_kitsu = [row for row in selected if not row["kitsu_id"]]
    kitsu_ids = await bulk_resolve_to_kitsu(
        mal_ids=list(dict.fromkeys(str(row["mal_id"]) for row in unresolved_kitsu if row["mal_id"])),
        anilist_ids=list(dict.fromkeys(str(row["anilist_id"]) for row in unresolved_kitsu if row["anilist_id"])),
        skip_external=True,
    )
    for row in unresolved_kitsu:
        row["kitsu_id"] = kitsu_ids.get(f"anilist:{row['anilist_id']}") or kitsu_ids.get(f"mal:{row['mal_id']}")
    requested = list(dict.fromkeys(row["anilist_id"] for row in selected if row["anilist_id"]))
    requested.extend(aid for aid in known_features if aid not in requested)
    unknown = [aid for aid in requested if aid not in known_features][:200]
    known_features.update(await get_features(unknown))
    relations = list(
        dict.fromkeys(
            related
            for aid in requested
            if aid in known_features
            for related in related_ids(known_features[aid])
            if related not in known_features
        )
    )[:100]
    known_features.update(await get_features(relations, max_batches=2))
    return known_features


def prepared_items(rows: list[dict], features: dict[int, dict], franchises: dict[int, int], user: dict) -> list[dict]:
    results = []
    for candidate in _unique_candidates(rows):
        aid, mid = candidate["anilist_id"], candidate["mal_id"]
        media = features.get(aid) or (candidate["media"] if candidate["source"] != "mal" else {})
        mal = candidate.get("mal_media") or {}
        mid = mid or media.get("idMal")
        if not (aid or mid):
            continue
        titles = media.get("title") or {}
        alt_titles = mal.get("alternative_titles") or {}
        language = user.get("title_language") or "english"
        preferred = (
            "romaji"
            if user.get("rec_language") == "ja"
            else {"japanese": "native", "romaji": "romaji"}.get(language, "english")
        )
        name = (
            titles.get(preferred)
            or titles.get("romaji")
            or titles.get("english")
            or titles.get("userPreferred")
            or alt_titles.get({"native": "ja", "english": "en"}.get(preferred))
            or mal.get("title")
        )
        if not name:
            continue
        # Only MAL/Jikan know this title (AniList had no features for it). Without relations the
        # later-season checks can't run, so skip titles that read like a continuation.
        lite = not media and bool(mal)
        if lite and any(_CONTINUATION.search(title or "") for title in (name, mal.get("title"))):
            continue
        desc = clean_html(media.get("description") or mal.get("synopsis") or "")
        al_cover = media.get("coverImage") or {}
        mal_cover = mal.get("main_picture") or {}
        poster_al = best_cover(al_cover) or None
        poster_mal = mal_cover.get("large") or mal_cover.get("medium")
        format_name = media.get("format") or (mal.get("media_type") or "").upper() or None
        genres = media.get("genres")
        lite_tags = []
        if genres is None and "genres" in mal:
            genres, lite_tags = split_mal_genres([genre["name"] for genre in (mal["genres"] or []) if genre.get("name")])
        results.append(
            {
                "id": f"mal:{mid}" if mid else f"anilist:{aid}",
                "name": name,
                "type": "movie" if format_name == "MOVIE" else "series",
                "poster": poster_al or poster_mal or "",
                "poster_al": poster_al,
                "poster_mal": poster_mal,
                "background": media.get("bannerImage"),
                "description": desc,
                "anilist_id": str(aid) if aid else None,
                "mal_id": str(mid) if mid else None,
                "kitsu_id": candidate.get("kitsu_id"),
                "is_adult": media.get("isAdult") is True or mal.get("nsfw") == "black",
                "adult_known": isinstance(media.get("isAdult"), bool) or mal.get("nsfw") in {"white", "gray", "black"},
                "score": (media.get("averageScore") or 0) / 10 or mal.get("mean") or 0,
                "year": media.get("seasonYear")
                or (media.get("startDate") or {}).get("year")
                or (mal.get("start_season") or {}).get("year"),
                "episodes": media.get("episodes") or mal.get("num_episodes"),
                "popularity": media.get("popularity") or mal.get("popularity") or 0,
                "popularity_source": "anilist" if media.get("popularity") else "mal",
                "format": format_name,
                "genres": genres,
                # Hide tags filters rows by these, as it does Discover and search.
                "tags": anilist_tags(media.get("tags") or lite_tags),
                "status": media.get("status") or mal.get("status"),
                "duration": media.get("duration") or (mal.get("average_episode_duration") or 0) / 60,
                # A lite title is its own franchise; negative IDs never collide with AniList's.
                "franchise": franchises.get(aid) if not lite else (franchises.get(aid) or (-int(mid) if mid else None)),
                "lite": lite,
                "studios": list(studio_ids(media)),
                "votes": candidate["votes"],
                "seasonal": candidate.get("seasonal", False),
            }
        )
    return results


def fallback_items(items: list[dict], features: dict[int, dict], franchises: dict[int, int], user: dict) -> list[dict]:
    result = []
    for item in items:
        aid = int(item.get("anilist_id") or 0)
        if media := features.get(aid):
            result.extend(prepared_items([anime_candidate(media, "fallback")], features, franchises, user))
        else:
            result.append(item.copy())
    return result
