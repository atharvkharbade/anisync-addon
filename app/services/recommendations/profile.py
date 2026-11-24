"""Build a signed taste vector and score titles against it."""

from collections import defaultdict
from datetime import UTC, datetime
from math import floor, sqrt

RATINGS = (-1.5, -1.5, -1.1, -0.7, -0.2, 0.3, 0.8, 1.3, 1.8, 2.5, 3.0)
STATUSES = {"completed": 1.0, "watching": 0.8, "on_hold": 0.3, "planning": 0.2}
# Each bucket is scaled by its size so long tag or staff lists do not dominate a title.
FEATURE_WEIGHTS = {"genre": 0.9, "tag": 0.7, "studio": 0.9, "staff": 0.9, "decade": 0.6, "format": 0.3, "source": 0.3}
MIN_DATE = datetime.min.replace(tzinfo=UTC)
STAFF_ROLES = {"director", "series composition", "original creator", "original work", "original story"}
Feature = tuple[str, str]
Vector = dict[Feature, float]


def activity_date(show: dict) -> datetime:
    return max(
        (
            value if value.tzinfo else value.replace(tzinfo=UTC)
            for key in ("updated_at", "completed_at")
            if isinstance(value := show.get(key), datetime)
        ),
        default=MIN_DATE,
    )


def item_weight(show: dict, now: datetime) -> float:
    date = activity_date(show)
    age = max(0, (now - date).total_seconds() / 86400)
    recency = 0.5 if date == MIN_DATE else max(0.25, 2 ** (-age / 90))
    rating = show.get("rating") or 0
    if rating > 0:
        rating = max(1, min(10, rating))
        lower = floor(rating)
        weight = RATINGS[lower] + (rating - lower) * (RATINGS[min(10, lower + 1)] - RATINGS[lower])
    else:
        weight = 1.0

    status = show.get("status")
    if status == "dropped":
        return -0.5 * abs(weight) * recency if (show.get("progress") or 0) >= 3 else 0
    status_weight = STATUSES.get(status, 0)
    bonus = 0.5 if status_weight and (show.get("repeat") or 0) > 0 else 0
    return weight * status_weight * recency + bonus


def sample_history(rows: list[dict], now: datetime, *, hide_nsfw: bool = True, limit: int = 200) -> list[dict]:
    weighted = [(item_weight(row, now), row) for row in rows if not (hide_nsfw and row.get("is_adult"))]
    ordered = sorted(weighted, key=lambda pair: (abs(pair[0]), activity_date(pair[1])), reverse=True)
    return [row for weight, row in ordered[: min(limit, 200)] if weight]


def studio_ids(media: dict) -> tuple[str, ...]:
    return tuple(
        str(node["id"])
        for node in (media.get("studios") or {}).get("nodes") or []
        if node and node.get("id") and node.get("isAnimationStudio", True)
    )


def key_staff(edge: dict) -> bool:
    role = (edge.get("role") or "").split("(", 1)[0].strip().casefold()
    return role in STAFF_ROLES


def _features(media: dict) -> Vector:
    year = media.get("seasonYear") or (media.get("startDate") or {}).get("year")
    buckets = {
        "genre": {genre: 1.0 for genre in media.get("genres") or [] if genre},
        "tag": {
            tag["name"]: max(0, min(100, tag.get("rank") or 0)) / 100
            for tag in media.get("tags") or []
            if tag and tag.get("name") and not (tag.get("isGeneralSpoiler") or tag.get("isMediaSpoiler"))
        },
        "studio": dict.fromkeys(studio_ids(media), 1.0),
        "staff": {
            str(edge["node"]["id"]): 1.0
            for edge in (media.get("staff") or {}).get("edges") or []
            if edge and key_staff(edge) and (edge.get("node") or {}).get("id")
        },
        "source": {media["source"]: 1.0} if media.get("source") else {},
        "format": {media["format"]: 1.0} if media.get("format") else {},
        "decade": {str(year // 10 * 10): 1.0} if year else {},
    }
    return {
        (bucket, key): rank * FEATURE_WEIGHTS[bucket] / sqrt(len(values))
        for bucket, values in buckets.items()
        for key, rank in values.items()
        if rank
    }


def _normalize(vector: Vector) -> Vector:
    norm = sqrt(sum(weight * weight for weight in vector.values()))
    return {key: weight / norm for key, weight in vector.items() if weight} if norm else {}


def build_profile(sample: list[dict], features: dict[int, dict], now: datetime, *, hide_nsfw: bool = True) -> Vector:
    profile = defaultdict(float)
    for show in sample:
        media = features.get(int(show.get("anilist_id") or 0))
        if not media or (hide_nsfw and media.get("isAdult")):
            continue
        weight = item_weight(show, now)
        for feature, scale in _features(media).items():
            profile[feature] += weight * scale
    return _normalize(profile)


def profile_score(profile: Vector, media: dict) -> float:
    candidate = _normalize(_features(media))
    overlap = sum(profile.get(key, 0) * value for key, value in candidate.items())
    return max(0.0, min(1.0, overlap))


def top_features(profile: Vector, bucket: str, count: int) -> list[str]:
    ranked = sorted(((-weight, key) for (kind, key), weight in profile.items() if kind == bucket and weight > 0))
    return [key for _, key in ranked[:count]]
