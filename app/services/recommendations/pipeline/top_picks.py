"""Discovery and ranking for the generic Top Picks and Favorites rows."""

from collections import Counter
from datetime import datetime
from json import dumps

from app.services.recommendations.filters import matches_filters
from app.services.recommendations.profile import Vector, profile_score, top_features
from app.services.recommendations.shared_cache import FEATURE_FIELDS, get_discovery
from app.services.recommendations.slots import union_slot_items

SEASONS = ("WINTER", "SPRING", "SUMMER", "FALL")
ROW_LIMIT = 30
SEASONAL_LIMIT = 5
PRIOR_SCORE = 70
PRIOR_POPULARITY = 5000


def seasons(now: datetime) -> tuple[tuple[int, str], tuple[int, str]]:
    quarter = (now.month - 1) // 3
    return (now.year, SEASONS[quarter]), (now.year - (quarter == 0), SEASONS[quarter - 1])


async def discover_top_picks(profile: Vector, now: datetime, *, hide_nsfw: bool) -> tuple[list[dict], list[dict]]:
    discovered = []
    for feature, filter_name, count in (("genre", "genre_in", 2), ("tag", "tag_in", 2)):
        values = top_features(profile, feature, count)
        if not values:
            continue
        query = f"""
            query ($values: [String], $adult: Boolean) {{
                Page(perPage: 18) {{
                    media(type: ANIME, {filter_name}: $values, isAdult: $adult, sort: POPULARITY_DESC) {{
                        {FEATURE_FIELDS}
                    }}
                }}
            }}
        """
        discovered.extend(
            await get_discovery(
                dumps((feature, sorted(values), hide_nsfw)),
                query,
                {"values": values, "adult": False if hide_nsfw else None},
                (("Page", "media"),),
            )
        )
    studio = top_features(profile, "studio", 1)
    if studio:
        query = f"""
            query ($id: Int) {{
                Studio(id: $id) {{
                    media(perPage: 18, isMain: true, sort: POPULARITY_DESC) {{
                        nodes {{ {FEATURE_FIELDS} }}
                    }}
                }}
            }}
        """
        discovered.extend(
            await get_discovery(
                f"studio:{studio[0]}",
                query,
                {"id": int(studio[0])},
                (("Studio", "media", "nodes"),),
            )
        )
    if not profile:
        return discovered, []

    (year, season), (last_year, last_season) = seasons(now)
    query = f"""
        query ($year: Int, $season: MediaSeason, $lastYear: Int, $lastSeason: MediaSeason, $adult: Boolean) {{
            current: Page(perPage: 12) {{
                media(type: ANIME, season: $season, seasonYear: $year, isAdult: $adult, sort: POPULARITY_DESC) {{
                    {FEATURE_FIELDS}
                }}
            }}
            last: Page(perPage: 12) {{
                media(type: ANIME, season: $lastSeason, seasonYear: $lastYear, isAdult: $adult, sort: POPULARITY_DESC) {{
                    {FEATURE_FIELDS}
                }}
            }}
        }}
    """
    recent = await get_discovery(
        f"season:{year}:{season}:{hide_nsfw}",
        query,
        {
            "year": year,
            "season": season,
            "lastYear": last_year,
            "lastSeason": last_season,
            "adult": False if hide_nsfw else None,
        },
        (("current", "media"), ("last", "media")),
    )
    return discovered, recent


def bayesian_score(media: dict) -> float:
    score = media.get("averageScore")
    if not score:
        return PRIOR_SCORE / 100
    popularity = media.get("popularity") or 0
    return (popularity * score + PRIOR_POPULARITY * PRIOR_SCORE) / (popularity + PRIOR_POPULARITY) / 100


def rank_top_picks(
    rows: list[list[dict]],
    discovered: list[dict],
    features: dict[int, dict],
    profile: Vector,
) -> list[dict]:
    ids = {item["id"] for item in discovered if item.get("seasonal")}
    unique = union_slot_items([*rows, discovered])
    ranked = []
    for item in unique:
        media = features.get(int(item.get("anilist_id") or 0), {})
        score = 0.7 * profile_score(profile, media) + 0.3 * bayesian_score(media)
        ranked.append((score, {**item, "seasonal": bool(item.get("seasonal") or item["id"] in ids)}))
    return [item for _, item in sorted(ranked, key=lambda pair: -pair[0])]


def rank_favorites(rows: list[list[dict]], features: dict[int, dict], profile: Vector) -> list[dict]:
    return sorted(
        union_slot_items(rows),
        key=lambda item: -profile_score(profile, features.get(int(item.get("anilist_id") or 0), {})),
    )


def diverse_top_picks(primary: list[dict], padding: list[dict], *, limit: int = ROW_LIMIT) -> list[dict]:
    """Enforce caps on the returned row, including when the row stays short."""
    items = union_slot_items([primary, padding])
    positions = {item["id"]: index for index, item in enumerate(items)}
    seasonal_ids = {item["id"] for item in items if item.get("seasonal")}
    ranked_seasonal = [item for item in items if item["id"] in seasonal_ids]
    others = [item for item in items if item["id"] not in seasonal_ids]
    genre_count = Counter()
    franchises = Counter()
    studios = Counter()
    selected = []
    seasonal_count = 0
    seasonal_limit = min(SEASONAL_LIMIT, max(1, int(0.15 * limit + 0.5)))
    for item in [*ranked_seasonal, *others]:
        is_seasonal = item["id"] in seasonal_ids
        if is_seasonal and seasonal_count >= seasonal_limit:
            continue
        genre = (item.get("genres") or [None])[0]
        franchise = item.get("franchise")
        animation_studios = set(item.get("studios", []))
        if (
            (genre and genre_count[genre] >= limit // 2)
            or (franchise is not None and franchises[franchise] >= 2)
            or any(studios[studio] >= 3 for studio in animation_studios)
        ):
            continue
        selected.append(item)
        seasonal_count += is_seasonal
        genre_count[genre] += 1
        if franchise is not None:
            franchises[franchise] += 1
        studios.update(animation_studios)
        if len(selected) == limit:
            break

    selected.sort(key=lambda item: positions[item["id"]])
    dominant = next((genre for genre, count in genre_count.items() if genre and count * 2 > len(selected)), None)
    if dominant:
        excess = 2 * genre_count[dominant] - len(selected)
        for index in range(len(selected) - 1, -1, -1):
            item = selected[index]
            if (item.get("genres") or [None])[0] == dominant:
                selected.pop(index)
                excess -= 1
                if not excess:
                    break
    return selected


def eligible_fallbacks(items: list[dict], user: dict, watched: tuple[set, set, set, set] | None = None) -> list[dict]:
    return [item for item in items if matches_filters(item, user, watched, strict_metadata=True)]
