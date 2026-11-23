import asyncio
from collections.abc import Awaitable, Callable

from quart import current_app

from app.api import simkl as simkl_api
from app.lib.log import get_logger
from app.lib.simkl_credentials import simkl_version_for_token

logger = get_logger("auth")


class SimklTokenUnavailableError(Exception):
    pass


async def call_with_simkl_token[T](
    user_id: str, fn: Callable[[str], Awaitable[T]], *, count_strikes: bool = True, token_hint: str | None = None
) -> T:
    from app.services.db import (
        get_or_refresh_simkl_token,
        handle_invalid_simkl_token,
        reset_simkl_error_counter,
    )
    from app.services.db.tokens import mark_simkl_reconnect

    # Existing V1 callers already loaded a usable token and never refresh it.
    token = token_hint if token_hint and simkl_version_for_token(token_hint) == "v1" else None
    if not token:
        token = await get_or_refresh_simkl_token(user_id)
    if not token:
        raise SimklTokenUnavailableError("Simkl token is unavailable")

    try:
        try:
            result = await fn(token)
        except simkl_api.SimklTokenInvalidError:
            if simkl_version_for_token(token) == "v1":
                if count_strikes:
                    handle_invalid_simkl_token(user_id)
                raise
            replacement = await get_or_refresh_simkl_token(user_id, force=True, rejected_token=token)
            if not replacement or replacement == token:
                raise
            token = replacement
            try:
                result = await fn(token)
            except simkl_api.SimklTokenInvalidError:
                if count_strikes:
                    handle_invalid_simkl_token(user_id, expected_token=token)
                raise
    except simkl_api.SimklScopeError as error:
        mark_simkl_reconnect(user_id, token, error.reason)
        raise

    if count_strikes and result is not False:
        reset_simkl_error_counter(user_id)
    return result


async def _revoke_simkl_grants(refresh_tokens: set[str]) -> None:
    for token in refresh_tokens:
        try:
            async with asyncio.timeout(5):
                await simkl_api.revoke_refresh_token(token)
        except Exception as error:
            logger.warning("Simkl grant revocation failed: %s", type(error).__name__)


def schedule_simkl_revocation(*tokens: str | None) -> None:
    refresh_tokens = {token for token in tokens if token and token.startswith("simkl_rt_")}
    if refresh_tokens:
        try:
            current_app.add_background_task(_revoke_simkl_grants, refresh_tokens)
        except Exception as error:
            logger.warning("Could not schedule Simkl grant revocation: %s", type(error).__name__)
