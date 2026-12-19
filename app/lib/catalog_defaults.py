DISCOVERY_CATALOG_IDS = (
    "anisync_spotlight",
    "anisync_schedule",
    "anisync_seasonal",
    "anisync_trending",
    "anisync_top_airing",
    "anisync_highest_rated",
    "anisync_most_popular",
)


def new_episode_badge_enabled(user: dict) -> bool:
    return user.get("enable_new_episodes_badge", user.get("sort_by_new_episodes", True))
