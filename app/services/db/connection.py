from datetime import UTC, datetime, timedelta

from pymongo.errors import OperationFailure
from pymongo.synchronous.collection import Collection

from app.lib.log import get_logger
from app.services.mongo import client as client
from app.services.mongo import db as db

logger = get_logger("http")


PURGE_RETENTION_DAYS = 30
META_TTL_MIGRATION_COLLECTIONS = (
    "tvdb_meta_cache",
    "fanart_meta_cache",
    "cinemeta_meta_cache",
    "kitsu_meta_cache",
    "tvdb_translation_cache",
    "tvdb_posters_cache",
    "tvdb_episodes_cache",
)


def _migrate_collection_to_purge_at(col: Collection, now: datetime) -> None:
    """Idempotently migrate a cache collection from expires_at TTL to purge_at TTL."""
    expires_idx = col.index_information().get("expires_at_1")
    if isinstance(expires_idx, dict) and "expireAfterSeconds" in expires_idx:
        try:
            col.drop_index("expires_at_1")
        except OperationFailure:
            pass

    col.update_many(
        {"purge_at": {"$exists": False}, "expires_at": {"$type": "date"}},
        [
            {
                "$set": {
                    "purge_at": {
                        "$dateAdd": {
                            "startDate": "$expires_at",
                            "unit": "day",
                            "amount": PURGE_RETENTION_DAYS,
                        }
                    }
                }
            }
        ],
    )
    col.update_many(
        {"purge_at": {"$exists": False}},
        {"$set": {"purge_at": now + timedelta(days=PURGE_RETENTION_DAYS)}},
    )
    col.create_index("purge_at", expireAfterSeconds=0)


def init_indexes():
    """Ensure database indexes on initialization."""
    try:
        db.get_collection("users").create_index("uid", unique=True)
        try:
            db.get_collection("users").create_index(
                "manifest_token", unique=True, partialFilterExpression={"manifest_token": {"$type": "string"}},
            )
        except OperationFailure as error:
            if error.code == 11000:
                logger.error("Duplicate manifest tokens found. Resolve duplicates before rebuilding the token index.")
            else:
                logger.error("Could not create the manifest token index: %s", error.code)
        db.get_collection("users").create_index("install_link_delivery.stremio.due_at", sparse=True)
        db.get_collection("users").create_index("mal_id")
        db.get_collection("users").create_index("anilist_id")
        db.get_collection("users").create_index("simkl_id")
        db.get_collection("users").create_index(
            "created_at",
            expireAfterSeconds=30 * 86400,
            partialFilterExpression={"is_guest": True},
        )

        db.get_collection("rate_limits").create_index([("ip", 1), ("route", 1), ("timestamp", -1)])
        db.get_collection("rate_limits").create_index("timestamp", expireAfterSeconds=60)
        db.get_collection("kitsu_login_limits").create_index("expires_at", expireAfterSeconds=0)
        db.get_collection("legacy_uid_observations").create_index("expires_at", expireAfterSeconds=0)
        db.get_collection("legacy_uid_observations").create_index("day")
        db.get_collection("users").create_index("legacy_uid_migration.stremio.due_at", sparse=True)
        db.get_collection("tracker_signin_attempts").create_index("expires_at", expireAfterSeconds=0)
        db.get_collection("tracker_signin_attempts").create_index("target_uid")
        db.get_collection("tracker_account_claims").create_index("expires_at", expireAfterSeconds=0)
        transfers = db.get_collection("tracker_account_transfers")
        transfers.create_index("keys")
        transfers.create_index("winner.uid")
        transfers.create_index("loser.uid")
        authority = db.get_collection("playback_login_authority")
        for provider in ("mal", "anilist", "simkl"):
            authority.create_index(f"ids.{provider}", sparse=True)
        for name in ("playback_login_limits", "stremio_signin_attempts", "nuvio_signin_attempts"):
            db.get_collection(name).create_index("expires_at", expireAfterSeconds=0)
        for provider in ("stremio", "nuvio"):
            grants = db.get_collection(f"{provider}_user_grants")
            grants.create_index("identity", unique=True)
            grants.create_index("watched_due_at", sparse=True)
            grants.create_index("push_due_at", sparse=True)
            grants.create_index("watched_poll_at", sparse=True)
            db.get_collection(f"{provider}_signin_attempts").create_index("binding")
            db.get_collection(f"{provider}_signin_attempts").create_index("target_uid")
        db.get_collection("kitsu_user_grants").create_index("refresh_token_sha256")
        db.get_collection("kitsu_user_leases").create_index("expires_at", expireAfterSeconds=0)
        db.get_collection("sessions").create_index("expiry", expireAfterSeconds=0)
        db.get_collection("fribb_mappings").create_index("kitsu_id")
        db.get_collection("fribb_mappings").create_index("mal_id")
        db.get_collection("fribb_mappings").create_index("anilist_id")
        db.get_collection("fribb_mappings").create_index("tmdb_id")
        db.get_collection("fribb_mappings").create_index("tmdb_tv_id")
        db.get_collection("fribb_mappings").create_index("tmdb_movie_id")
        db.get_collection("afl_episode_types").create_index("mal_id", unique=True)
        db.get_collection("tmdb_release_cache").create_index("tmdb_movie_id", unique=True)
        db.get_collection("jikan_cache").create_index([("mal_id", 1), ("episode", 1)])
        db.get_collection("jikan_cache").create_index("cached_at", expireAfterSeconds=168 * 3600)

        # id_cache indexes and legacy expiration backfill
        db.get_collection("id_cache").create_index("kitsu_id")
        db.get_collection("id_cache").create_index("mal_id")
        db.get_collection("id_cache").create_index("anilist_id")
        db.get_collection("id_cache").create_index("simkl_id")
        db.get_collection("id_cache").create_index("imdb_id")
        db.get_collection("id_cache").create_index("tmdb_id")
        db.get_collection("id_cache").create_index("expires_at", expireAfterSeconds=0)
        playback_history = db.get_collection("playback_anime_history")
        playback_history.create_index("expires_at", expireAfterSeconds=0)
        playback_history.create_index([("uid", 1), ("provider", 1)])

        # id_fallback_misses collection to prevent upstream rate-limit hammer on failed fallbacks
        db.get_collection("id_fallback_misses").create_index("expires_at", expireAfterSeconds=0)
        db.get_collection("id_fallback_misses").create_index([("source", 1), ("source_id", 1)])

        # Caching collections indexes
        db.get_collection("user_watchlist_cache").create_index([("uid", 1), ("tracker", 1), ("status", 1)])
        db.get_collection("user_watchlist_cache").create_index("expires_at", expireAfterSeconds=0)

        db.get_collection("user_anime_status_cache").create_index([("uid", 1), ("mal_id", 1), ("anilist_id", 1), ("simkl_id", 1)])
        db.get_collection("user_anime_status_cache").create_index([("uid", 1), ("kitsu_link_id", 1), ("kitsu_id", 1)])
        db.get_collection("user_anime_status_cache").create_index("expires_at", expireAfterSeconds=0)

        db.get_collection("anilist_airing_cache").create_index("anilist_id")
        db.get_collection("anilist_airing_cache").create_index("expires_at", expireAfterSeconds=0)

        db.get_collection("kitsu_search_cache").create_index([("query", 1), ("offset", 1)])
        db.get_collection("kitsu_search_cache").create_index("expires_at", expireAfterSeconds=0)

        db.get_collection("kitsu_meta_cache").create_index("kitsu_id", unique=True)

        db.get_collection("anizp_meta_cache").create_index("key", unique=True)
        db.get_collection("anizp_meta_cache").create_index("expires_at", expireAfterSeconds=0)

        db.get_collection("cinemeta_meta_cache").create_index([("imdb_id", 1), ("media_type", 1)], unique=True)

        db.get_collection("fanart_meta_cache").create_index([("kind", 1), ("ext_id", 1)], unique=True)

        db.get_collection("tvdb_meta_cache").create_index([("kind", 1), ("ext_id", 1)], unique=True)

        db.get_collection("tvdb_translation_cache").create_index([("kind", 1), ("ext_id", 1), ("lang", 1)], unique=True)
        db.get_collection("tvdb_posters_cache").create_index([("kind", 1), ("ext_id", 1)], unique=True)
        db.get_collection("tvdb_episodes_cache").create_index([("tvdb_id", 1), ("lang", 1)], unique=True)

        now = datetime.now(UTC).replace(tzinfo=None)
        for col_name in META_TTL_MIGRATION_COLLECTIONS:
            _migrate_collection_to_purge_at(db.get_collection(col_name), now)

        db.get_collection("tvdb_auth").create_index("expires_at", expireAfterSeconds=0)

        db.get_collection("tvdb_remote_ids").create_index("imdb_id", unique=True)
        db.get_collection("tvdb_remote_ids").create_index("expires_at", expireAfterSeconds=0)

        db.get_collection("anilist_meta_cache").create_index("anilist_id", unique=True)
        db.get_collection("anilist_meta_cache").create_index("expires_at", expireAfterSeconds=0)

        db.get_collection("show_details_cache").create_index("key", unique=True)
        db.get_collection("show_details_cache").create_index("expires_at", expireAfterSeconds=0)

        db.get_collection("show_page_catalog_cache").create_index("key", unique=True)
        db.get_collection("show_page_catalog_cache").create_index("expires_at", expireAfterSeconds=0)

        disc_col = db.get_collection("discovery_catalogs_cache")
        disc_indexes = disc_col.index_information()
        if "catalog_id_1" in disc_indexes:
            try:
                disc_col.drop_index("catalog_id_1")
            except OperationFailure:
                pass
        disc_col.create_index([("catalog_id", 1), ("source", 1)], unique=True)

        custom_cache_col = db.get_collection("custom_catalog_cache")
        custom_cache_col.create_index("cache_key", unique=True)
        custom_cache_col.create_index("owner_uid")
        custom_cache_col.create_index("purge_at", expireAfterSeconds=0)

        tmdb_prov_col = db.get_collection("tmdb_providers_cache")
        tmdb_prov_col.create_index([("media", 1), ("region", 1)], unique=True)
        tmdb_prov_col.create_index("expires_at", expireAfterSeconds=0)

        tmdb_avail_col = db.get_collection("tmdb_provider_availability_cache")
        tmdb_avail_col.create_index([("media", 1), ("region", 1)], unique=True)
        tmdb_avail_col.create_index("expires_at", expireAfterSeconds=0)

        tmdb_disc_col = db.get_collection("tmdb_discover_cache")
        tmdb_disc_col.create_index([("provider_id", 1), ("media", 1), ("region", 1)], unique=True)
        tmdb_disc_col.create_index("expires_at", expireAfterSeconds=0)

        tmdb_enrich_col = db.get_collection("tmdb_anilist_enrichment_cache")
        tmdb_enrich_col.create_index("key", unique=True)
        tmdb_enrich_col.create_index("purge_at", expireAfterSeconds=0)
        db.get_collection("tmdb_credits_cache").create_index("expires_at", expireAfterSeconds=0)
        db.get_collection("tmdb_person_search_cache").create_index("expires_at", expireAfterSeconds=0)
        db.get_collection("tmdb_images_cache").create_index("expires_at", expireAfterSeconds=0)
        db.get_collection("english_title_cache").create_index("expires_at", expireAfterSeconds=0)

        db.get_collection("recommendations_cache").create_index("uid", unique=True)
        # Account deletion and transfers also clear rows keyed by the legacy ``user_id`` field.
        db.get_collection("recommendations_cache").create_index("user_id", sparse=True)
        db.get_collection("recommendations_cache").create_index("expires_at", expireAfterSeconds=0)
        for name in ("anime_features", "anime_recs", "anime_rec_discovery"):
            db.get_collection(name).create_index("expires_at", expireAfterSeconds=0)
        db.get_collection("anime_features").create_index("mal_id")

        db.get_collection("banner_ratios").create_index("url", unique=True)
        for name in ("player_sessions", "event_jobs", "episode_syncs"):
            collection = db.get_collection(name)
            collection.create_index("uid")
            collection.create_index("purge_at", expireAfterSeconds=0)
        db.get_collection("player_sessions").create_index([("state", 1), ("recoverable_at", 1)])
        db.get_collection("event_jobs").create_index(
            "fallback_key", unique=True, partialFilterExpression={"fallback_key": {"$exists": True}}
        )
        db.get_collection("event_jobs").create_index(
            "resume_key", unique=True, partialFilterExpression={"resume_key": {"$exists": True}}
        )
        db.get_collection("event_jobs").create_index([("state", 1), ("due_at", 1)])
        db.get_collection("event_jobs").create_index([("state", 1), ("claim_until", 1), ("due_at", 1)])
        db.get_collection("resume_writes").create_index("uid")
        db.get_collection("resume_writes").create_index("purge_at", expireAfterSeconds=0)
        db.get_collection("tracker_write_leases").create_index("expires_at", expireAfterSeconds=0)

        compare_col = db.get_collection("tracker_compare_cache")
        compare_col.create_index("key", unique=True)
        compare_col.create_index("uid")
        compare_col.create_index("expires_at", expireAfterSeconds=0)

    except Exception:
        logger.exception("Failed to initialize database indexes")


init_indexes()

users_collection: Collection = db.get_collection("users")
id_cache_collection: Collection = db.get_collection("id_cache")
jikan_cache_collection: Collection = db.get_collection("jikan_cache")
id_fallback_misses_collection: Collection = db.get_collection("id_fallback_misses")
fanart_meta_cache_collection: Collection = db.get_collection("fanart_meta_cache")
tvdb_meta_cache_collection: Collection = db.get_collection("tvdb_meta_cache")
tvdb_translation_cache_collection: Collection = db.get_collection("tvdb_translation_cache")
tvdb_posters_cache_collection: Collection = db.get_collection("tvdb_posters_cache")
tvdb_episodes_cache_collection: Collection = db.get_collection("tvdb_episodes_cache")
tvdb_auth_collection: Collection = db.get_collection("tvdb_auth")
tvdb_remote_ids_collection: Collection = db.get_collection("tvdb_remote_ids")
