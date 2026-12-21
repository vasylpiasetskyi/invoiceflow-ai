"""Chores the worker process runs on a timer next to the job loop.

Only one for now: deleting expired visitor sandboxes, once an hour. Running it inside
the worker means a deploy needs no cron or extra service. With several worker
processes each one runs it; that is safe, since a second run finds nothing to delete.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from contextlib import suppress
from datetime import UTC, datetime, timedelta

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from invoiceflow.demo.sandbox import delete_expired_sandboxes
from invoiceflow.storage.base import Storage

logger = logging.getLogger(__name__)

SANDBOX_CLEANUP_INTERVAL = timedelta(hours=1)


async def run_every(
    stop: asyncio.Event,
    interval: timedelta,
    step: Callable[[], Awaitable[object]],
    name: str,
) -> None:
    """Run `step` now and then every `interval` until `stop` is set.

    A failing step is logged and tried again at the next interval; it never stops the
    process or the job loop.
    """
    while not stop.is_set():
        try:
            await step()
        except Exception:
            logger.exception("%s failed", name)
        with suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), interval.total_seconds())


def sandbox_cleanup(
    sessions: async_sessionmaker[AsyncSession],
    storage: Storage,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> Callable[[], Awaitable[list[str]]]:
    async def step() -> list[str]:
        return await delete_expired_sandboxes(sessions, storage, now=now())

    return step
