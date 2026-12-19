import asyncio
from contextlib import asynccontextmanager

from app.lib.log import get_logger
from app.services.db.write_leases import release_write_lease, wait_for_write_lease

_logger = get_logger("sync")


class SimklWriteBusyError(Exception):
    pass


@asynccontextmanager
async def simkl_write_lease(user: dict, *, wait: float = 5):
    account = user.get("simkl_id")
    key = f"simkl_write:{account}" if account else f"simkl_write:uid:{user['uid']}"
    owner = await wait_for_write_lease(key, wait)
    if owner is None:
        raise SimklWriteBusyError
    try:
        async with asyncio.timeout(25):
            yield
    finally:
        try:
            release_write_lease(key, owner)
        except Exception as error:
            _logger.warning("Could not release Simkl write lease: %s", type(error).__name__)
