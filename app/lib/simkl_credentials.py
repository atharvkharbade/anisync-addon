from dataclasses import dataclass, field
from typing import Literal

from config import Config

SimklVersion = Literal["v1", "v2"]
SIMKL_V2_GRANT_FIELDS = (
    "simkl_token_version",
    "simkl_refresh_token",
    "simkl_expires_at",
    "simkl_refresh_expires_at",
    "simkl_scope",
    "simkl_needs_reconnect",
    "simkl_reconnect_reason",
)


@dataclass(frozen=True)
class SimklCredentials:
    version: SimklVersion
    client_id: str
    client_secret: str = field(repr=False)
    authorize_url: str
    token_url: str


def simkl_credentials(version: SimklVersion) -> SimklCredentials:
    if version == "v2":
        return SimklCredentials(
            "v2",
            Config.SIMKL_V2_CLIENT_ID,
            Config.SIMKL_V2_CLIENT_SECRET,
            "https://simkl.com/oauth2/authorize",
            "https://api.simkl.com/oauth2/token",
        )
    if version == "v1":
        return SimklCredentials(
            "v1",
            Config.SIMKL_CLIENT_ID,
            Config.SIMKL_CLIENT_SECRET,
            "https://simkl.com/oauth/authorize",
            f"{Config.SIMKL_API_URL}/oauth/token",
        )
    raise ValueError("Unknown Simkl credential version")


def simkl_version_for_token(token: str) -> SimklVersion:
    return "v2" if token.startswith("simkl_at_") else "v1"
