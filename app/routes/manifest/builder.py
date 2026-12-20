from config import Config

from .catalogs import CATALOGS, filter_user_catalogs

MANIFEST = {
    "id": "com.anisync.stremio",
    "version": Config.APP_VERSION,
    "name": "AniSync",
    "logo": f"{Config.PROTOCOL}://{Config.REDIRECT_URL}/logo.png",
    "icon": f"{Config.PROTOCOL}://{Config.REDIRECT_URL}/logo.png",
    "description": "Sync your anime with MyAnimeList, AniList, Simkl and Kitsu, with your watchlists, personal recommendations and rich show pages.",
    "types": ["anime", "series", "movie"],
    "resources": ["subtitles", "catalog", "meta"],
    "idPrefixes": ["kitsu", "mal", "anilist", "simkl"],
    "catalogs": CATALOGS,
    "behaviorHints": {
        "configurable": True,
    },
}


def build_base_manifest() -> dict:
    """Returns unconfigured manifest forcing the user to configure."""
    unconfigured_manifest = MANIFEST.copy()
    unconfigured_manifest["catalogs"] = []
    unconfigured_manifest["resources"] = ["subtitles"]
    unconfigured_manifest["behaviorHints"] = {
        "configurable": True,
        "configurationRequired": True,
    }
    return unconfigured_manifest


def build_user_manifest(user_id: str, user: dict | None, *, schedule_recommendations: bool = True) -> dict:
    """Builds user-tailored manifest based on active integrations and catalog settings."""
    if not user:
        return build_base_manifest()

    enable_recommendations = not user.get("is_guest") and user.get("enable_recommendations", False)

    from app.services.db.events import tracking_events_enabled

    user_manifest_data = MANIFEST.copy()
    resources = ["subtitles"]
    if tracking_events_enabled(user):
        resources.extend(
            {"name": name, "types": MANIFEST["types"].copy(), "idPrefixes": ["kitsu:", "mal:", "anilist:", "simkl:"]}
            for name in ("player", "library")
        )
    if user.get("catalog_only"):
        # Catalog only: another addon serves show pages, so AniSync leaves meta out (and its show-page rows).
        user_manifest_data["resources"] = ["subtitles", "catalog", *resources[1:]]
    else:
        # Show-page link catalogs are always listed, so the catalog and meta resources are always served.
        user_manifest_data["resources"] = ["subtitles", "catalog", "meta", *resources[1:]]

    # Trigger background recommendations update if enabled
    if enable_recommendations and schedule_recommendations:
        from app.services.recommendations import trigger_recommendation_update_background

        trigger_recommendation_update_background(str(user.get("uid") or user_id))

    user_manifest_data["catalogs"] = filter_user_catalogs(user)
    return user_manifest_data
