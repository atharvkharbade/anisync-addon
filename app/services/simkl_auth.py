import asyncio
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar

import httpx
from quart import current_app

from app.api import simkl as simkl_api
from app.lib.log import get_logger
from app.lib.simkl_credentials import simkl_version_for_token

logger = get_logger("auth")
# Set while synchronous code runs in a worker thread, where Quart background tasks can't be started.
_revocation_sink: ContextVar[set[str] | None] = ContextVar("simkl_revocation_sink", default=None)


class SimklTokenUnavailableError(Exception):
    pass


async def call_with_simkl_token[T](
    user_id: str, fn: Callable[[str], Awaitable[T]], *, count_strikes: bool = True, token_hint: str | None = None
) -> T:
    from app.services.db import (
        get_or_refresh_simkl_token,
        get_user,
        handle_invalid_simkl_token,
        record_simkl_budget,
        reset_simkl_error_counter,
        set_simkl_rate_limited,
        simkl_account_id,
    )
    from app.services.db.tokens import mark_simkl_reconnect

    # Existing V1 callers already loaded a usable token and never refresh it.
    token = token_hint if token_hint and simkl_version_for_token(token_hint) == "v1" else None
    if not token:
        token = await get_or_refresh_simkl_token(user_id)
    if not token:
        raise SimklTokenUnavailableError("Simkl token is unavailable")

    # Read the account before the call: a 429 must pause the account that made the request.
    account_id = simkl_account_id(user_id)

    def _observe(info: dict) -> None:
        if info.get("remaining") is not None:
            record_simkl_budget(user_id, info["remaining"], reset_at=info.get("reset_at"), simkl_id=account_id)

    try:
        with simkl_api.observe_rate_limits(_observe):
            try:
                result = await fn(token)
            except simkl_api.SimklTokenInvalidError:
                if simkl_version_for_token(token) == "v1":
                    if count_strikes:
                        handle_invalid_simkl_token(user_id, expected_token=token)
                    raise
                replacement = await get_or_refresh_simkl_token(user_id, force=True, rejected_token=token)
                if not replacement or replacement == token:
                    # Nothing left to refresh with, so this rejection is final. A failed refresh may be temporary.
                    if count_strikes and not (get_user(user_id) or {}).get("simkl_refresh_token"):
                        handle_invalid_simkl_token(user_id, expected_token=token)
                    raise
                token = replacement
                try:
                    result = await fn(token)
                except simkl_api.SimklTokenInvalidError:
                    if count_strikes:
                        handle_invalid_simkl_token(user_id, expected_token=token)
                    raise
    except simkl_api.SimklRateLimitError as error:
        set_simkl_rate_limited(
            user_id, account_id, error.retry_after, error_code=error.error_code, remaining=error.remaining,
        )
        raise
    except httpx.HTTPStatusError as error:
        if error.response.status_code == 429:
            set_simkl_rate_limited(
                user_id, account_id, simkl_api.parse_retry_after(error.response.headers.get("Retry-After")),
                error_code=simkl_api._error_code(error.response),
                remaining=simkl_api._parse_int_header(error.response, "x-ratelimit-remaining"),
            )
        raise
    except simkl_api.SimklScrobbleLimitedError as error:
        if not error.collision:
            set_simkl_rate_limited(
                user_id, account_id, error.retry_after, error_code=error.error_code, remaining=error.remaining,
            )
        raise
    except simkl_api.SimklScopeError as error:
        mark_simkl_reconnect(user_id, token, error.reason)
        raise

    if count_strikes and result is not False:
        reset_simkl_error_counter(user_id, expected_token=token)
    return result


async def _revoke_simkl_grants(refresh_tokens: set[str]) -> None:
    for token in refresh_tokens:
        try:
            async with asyncio.timeout(5):
                await simkl_api.revoke_refresh_token(token)
        except Exception as error:
            logger.warning("Simkl grant revocation failed: %s", type(error).__name__)


@contextmanager
def collect_simkl_revocations(sink: set[str]) -> Iterator[set[str]]:
    """Collect revocations into `sink` instead of scheduling them; schedule them later on the event loop."""
    token = _revocation_sink.set(sink)
    try:
        yield sink
    finally:
        _revocation_sink.reset(token)


def schedule_simkl_revocation(*tokens: str | None) -> None:
    refresh_tokens = {token for token in tokens if token and token.startswith("simkl_rt_")}
    sink = _revocation_sink.get()
    if refresh_tokens and sink is not None:
        sink.update(refresh_tokens)
        return
    if refresh_tokens:
        try:
            current_app.add_background_task(_revoke_simkl_grants, refresh_tokens)
        except Exception as error:
            logger.warning("Could not schedule Simkl grant revocation: %s", type(error).__name__)
