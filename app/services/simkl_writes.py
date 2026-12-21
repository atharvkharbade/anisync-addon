import asyncio
from contextlib import asynccontextmanager

from app.lib.log import get_logger
from app.services.db.write_leases import release_write_lease, wait_for_write_lease

_logger = get_logger("sync")


class SimklWriteBusyError(Exception):
    pass


class SimklWritePausedError(SimklWriteBusyError):
    """Simkl got paused (429) while this write waited for the lease."""


@asynccontextmanager
async def simkl_write_lease(user: dict, *, wait: float = 5):
    account = user.get("simkl_id")
    key = f"simkl_write:{account}" if account else f"simkl_write:uid:{user['uid']}"
    owner = await wait_for_write_lease(key, wait)
    if owner is None:
        raise SimklWriteBusyError
    try:
        from app.services.db.tokens import simkl_pause_until

        # Another worker may have hit a 429 while this one waited: don't send into the pause.
        if simkl_pause_until(str(user["uid"])) is not None:
            raise SimklWritePausedError
        async with asyncio.timeout(25):
            yield
    finally:
        try:
            release_write_lease(key, owner)
        except Exception as error:
            _logger.warning("Could not release Simkl write lease: %s", type(error).__name__)
