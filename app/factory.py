import asyncio
import logging
import os
import re
from pathlib import Path
from secrets import token_hex
from time import monotonic

from quart import g, request, url_for
from werkzeug.exceptions import HTTPException

from app.app import App
from app.lib.log import (
    correlation_id_var,
    get_logger,
    playback_event_resource,
    redact,
    setup_logging,
    user_id_from_path,
    user_id_var,
)
from app.lib.mongo_session import MongoSessionInterface
from app.routes.auth import auth_bp
from app.routes.catalog import catalog_bp
from app.routes.domain import redirect_legacy_browser
from app.routes.events import acknowledge_event, events_bp
from app.routes.manifest import manifest_bp
from app.routes.meta import meta_bp
from app.routes.poster import poster_bp
from app.routes.subtitles import subtitles_bp
from app.routes.ui import ui_bp
from app.routes.utils import is_valid_user_id
from app.services.http import close_client, init_client
from app.services.playback_events import sweep_event_jobs
from app.services.stremio_catalog_push import stop_pushes, sweep_pushes
from app.services.watched_push import stop_watched_pushes, sweep_watched_pushes
from config import Config

_http_logger = get_logger("http")
_REQUEST_ID = re.compile(r"[A-Za-z0-9-]{1,32}")
_INTEGER_SKIP = re.compile(r"[+-]?[0-9]{1,16}")


def create_app() -> App:
    app_ = App(__name__, template_folder="../templates")
    app_.config.from_object("config.Config")

    @app_.template_global()
    def static_asset(filename: str) -> str:
        modified = (Path(app_.static_folder) / filename).stat().st_mtime_ns
        return url_for("static", filename=filename, v=f"{app_.config['APP_VERSION']}-{modified}")

    # Set up custom MongoDB-backed session interface
    app_.session_interface = MongoSessionInterface()
    event_sweep = None
    push_sweep = None
    watched_sweep = None
    afl_sweep = None
    schedule_sweep = None
    transfer_sweep = None
    genre_warm_sweep = None

    @app_.before_serving
    async def startup():
        nonlocal event_sweep, push_sweep, watched_sweep, afl_sweep, schedule_sweep, transfer_sweep, genre_warm_sweep
        # The CLI configures worker logging before importing run:app. Reapply at
        # startup for launchers which configure uvicorn after importing the app.
        setup_logging()

        # First: nothing may read or save an account before SECRET_KEY is checked and saved logins are ready.
        from app.services.db import db as _db
        from app.services.secret_migration import migrate_secrets

        await migrate_secrets(_db)

        # Pre-generate logo if missing
        base_dir = os.path.dirname(os.path.abspath(__file__))
        logo_path = os.path.join(base_dir, "assets", "logo.png")
        if not os.path.exists(logo_path):
            try:
                os.makedirs(os.path.dirname(logo_path), exist_ok=True)
                from app.routes.manifest import save_logo_to_path

                save_logo_to_path(logo_path)
                _http_logger.info("Pre-generated static logo.png asset at startup.")
            except Exception:
                _http_logger.exception("Failed to pre-generate logo on startup")

        init_client()
        from app.api.jikan import warn_if_jikan_unconfigured

        warn_if_jikan_unconfigured()
        event_sweep = asyncio.create_task(sweep_event_jobs())
        push_sweep = asyncio.create_task(sweep_pushes())
        watched_sweep = asyncio.create_task(sweep_watched_pushes())

        # One-time database migration: convert legacy settings to catalog_configs
        try:
            from app.services.db.legacy_settings_migration import run_legacy_settings_migration

            run_legacy_settings_migration()
        except Exception:
            _http_logger.exception("Failed to run legacy settings migration")
        try:
            from app.services.db.trending_readd import run_trending_readd

            run_trending_readd()
        except Exception:
            _http_logger.exception("Failed to re-add Trending")
        try:
            from app.services.db.account_cleanup import resume_pending_deletions

            resume_pending_deletions(_db)
        except Exception:
            _http_logger.exception("Failed to finish interrupted account deletions")

        try:
            from app.services.stremio_credentials import encrypt_stored_credentials

            encrypt_stored_credentials()
        except Exception as error:
            # Only the type: a database error can quote the document it failed on.
            _http_logger.error("Failed to encrypt stored Stremio logins: %s", type(error).__name__)

        from app.routes.auth.tracker_transfers import run_stale_transfer_sweep, sweep_stale_transfers

        try:
            await run_stale_transfer_sweep()
        except Exception:
            _http_logger.exception("Failed to finish interrupted tracker transfers")
        transfer_sweep = asyncio.create_task(sweep_stale_transfers())

        # Ensure Fribb mappings are populated and schema is up-to-date in the background
        from app.lib.id_resolver import ensure_fribb_mappings
        from app.services.http import get_client

        asyncio.create_task(ensure_fribb_mappings(get_client()))

        # Start background task to update popular fallback anime covers automatically
        from app.services.recommendations import trigger_popular_fallbacks_update_background

        trigger_popular_fallbacks_update_background()

        # Start background task to pre-fetch and periodically update discovery catalogs
        from app.routes.catalog import trigger_discovery_catalogs_prefetch

        trigger_discovery_catalogs_prefetch()

        # Start background task to initialize dub database
        from app.services.dub_service import trigger_dub_sync_background

        trigger_dub_sync_background()

        from app.services.filler_list import refresh_afl_loop

        afl_sweep = asyncio.create_task(refresh_afl_loop())

        if Config.ANIMESCHEDULE_TOKEN:
            from app.services.animeschedule import refresh_animeschedule_loop

            schedule_sweep = asyncio.create_task(refresh_animeschedule_loop())

        from app.services.show_page_catalogs import warm_genre_catalogs_loop

        genre_warm_sweep = asyncio.create_task(warm_genre_catalogs_loop())

    @app_.after_serving
    async def shutdown():
        sweeps = [
            task
            for task in (event_sweep, push_sweep, watched_sweep, afl_sweep, schedule_sweep, transfer_sweep, genre_warm_sweep)
            if task
        ]
        for task in sweeps:
            task.cancel()
        if sweeps:
            await asyncio.gather(*sweeps, return_exceptions=True)
        await stop_pushes()
        await stop_watched_pushes()
        await close_client()

    @app_.before_request
    async def before_request_hook():
        g.request_started_at = monotonic()
        g.request_failed = False
        for name in ("X-Correlation-Id", "X-Request-Id"):
            request_id = request.headers.get(name, "").strip()[:32]
            if _REQUEST_ID.fullmatch(request_id):
                break
        else:
            request_id = token_hex(3)
        view_user_id = (request.view_args or {}).get("user_id")
        correlation_id_var.set(request_id)
        raw_path = request.scope.get("raw_path")
        g.event_resource = playback_event_resource(request.path)
        if not g.event_resource and raw_path:
            g.event_resource = playback_event_resource(raw_path.decode("ascii", errors="replace"))
        if g.event_resource:
            user_id_var.set(None)
        else:
            user_id_var.set(view_user_id if is_valid_user_id(view_user_id) else user_id_from_path(request.path))

        return await redirect_legacy_browser()

    @app_.teardown_request
    async def clear_request_log_context(_error):
        correlation_id_var.set(None)
        user_id_var.set(None)

    @app_.after_request
    async def after_request_hook(response):
        corr_id = correlation_id_var.get()
        # These responses are publicly cached and must not echo another visitor's request ID.
        if corr_id and request.endpoint not in ("ui.privacy_page", "ui.privacy_json"):
            response.headers["X-Correlation-Id"] = corr_id
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")

        started = getattr(g, "request_started_at", None)
        if started is not None:
            elapsed_ms = (monotonic() - started) * 1000
            internal_error = getattr(g, "request_failed", False)
            warning = response.status_code >= 400 or internal_error or elapsed_ms > Config.LOG_SLOW_MS
            path = request.path
            quiet_path = (
                path in ("/health", "/favicon.ico", "/static")
                or path.startswith(("/static/", "/logo."))
                or request.endpoint == "static"
            )
            if warning or (Config.LOG_ACCESS == "on" and not quiet_path):
                hints = []
                if request.url_rule and "/catalog/" in request.url_rule.rule:
                    if "search" in request.args:
                        hints.append("search=…")
                    skip = request.args.get("skip", "")
                    if _INTEGER_SKIP.fullmatch(skip):
                        hints.append(f"skip={int(skip)}")
                if hints:
                    path += " (" + " ".join(hints) + ")"
                event_resource = getattr(g, "event_resource", None)
                if event_resource:
                    action = getattr(g, "event_action", None)
                    safe_path = f"/{event_resource}" + (f" {action}" if action else "")
                else:
                    safe_path = "".join(char if char.isprintable() else "?" for char in redact(path))
                _http_logger.log(
                    logging.WARNING if warning else logging.INFO,
                    "%s %s → %d in %.0fms%s",
                    request.method, safe_path, response.status_code, elapsed_ms,
                    " (error)" if internal_error else "",
                )
        return response

    @app_.errorhandler(Exception)
    async def handle_unexpected_error(error):
        if getattr(g, "event_resource", None):
            if isinstance(error, HTTPException):
                return await acknowledge_event(200 if error.code == 404 else error.code)
            g.request_failed = True
            _http_logger.warning("Playback event request failed: %s", type(error).__name__)
            return await acknowledge_event(503)
        if isinstance(error, HTTPException):
            return error.description, error.code
        g.request_failed = True
        _http_logger.error("Unhandled application error", exc_info=error)
        path = request.path or ""
        if path.endswith(".json") or "/catalog/" in path or "/meta/" in path or "/subtitles/" in path:
            from app.routes.utils import respond_with
            payload = {"subtitles": []} if "/subtitles/" in path else ({"metas": []} if "/catalog/" in path else {"meta": {}})
            return await respond_with(payload, max_age=0)
        return "Internal Server Error", 500

    app_.register_blueprint(auth_bp)
    app_.register_blueprint(manifest_bp)
    app_.register_blueprint(subtitles_bp)
    app_.register_blueprint(events_bp)
    app_.register_blueprint(ui_bp)
    app_.register_blueprint(catalog_bp)
    app_.register_blueprint(meta_bp)
    app_.register_blueprint(poster_bp)

    return app_
