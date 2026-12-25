"""Authentication routes subpackage for AniSync.

Handles OAuth workflows for MyAnimeList, AniList, and Simkl,
as well as user session management.
"""

from app.routes.auth.anilist import (
    anilist_callback,
    anilist_save,
    authorize_anilist,
    disconnect_anilist,
)
from app.routes.auth.blueprint import auth_bp
from app.routes.auth.helpers import resolve_or_create_user
from app.routes.auth.addon_order import addon_order_status, addon_order_move
from app.routes.auth.kitsu import connect_kitsu, disconnect_kitsu
from app.routes.auth.mal import (
    authorize_mal,
    disconnect_mal,
    mal_callback,
    refresh_mal,
)
from app.routes.auth.nuvio import connect_nuvio, disconnect_nuvio, install_nuvio, start_nuvio_signin
from app.routes.auth.session import logout
from app.routes.auth.signin_choice import keep_signin_account, signin_account_choice
from app.routes.auth.simkl import (
    authorize_simkl,
    disconnect_simkl,
    simkl_callback,
)
from app.routes.auth.stremio import connect_stremio, disconnect_stremio, select_stremio_profile
from app.routes.auth.tracker_claims import tracker_account_choice
from app.routes.auth.watched_sync import watched_sync_preference, watched_sync_resync

__all__ = [
    "auth_bp",
    "addon_order_status",
    "addon_order_move",
    "logout",
    "authorize_mal",
    "mal_callback",
    "refresh_mal",
    "disconnect_mal",
    "authorize_anilist",
    "anilist_callback",
    "anilist_save",
    "disconnect_anilist",
    "authorize_simkl",
    "simkl_callback",
    "disconnect_simkl",
    "connect_kitsu",
    "disconnect_kitsu",
    "resolve_or_create_user",
    "connect_stremio",
    "disconnect_stremio",
    "select_stremio_profile",
    "connect_nuvio",
    "disconnect_nuvio",
    "install_nuvio",
    "start_nuvio_signin",
    "watched_sync_preference",
    "watched_sync_resync",
    "tracker_account_choice",
    "signin_account_choice",
    "keep_signin_account",
]
