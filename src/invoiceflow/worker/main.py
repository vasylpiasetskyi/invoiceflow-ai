"""`invoiceflow worker`: run the worker until SIGTERM or SIGINT.

Next to the job loop, the process deletes expired visitor sandboxes once an hour
(`housekeeping.py`).

On a signal the worker stops claiming jobs, finishes the one in progress and exits.
The container's stop grace period must be longer than one job (see docker-compose.yml).
"""

import asyncio
import signal
from contextlib import AsyncExitStack
from datetime import timedelta

from invoiceflow.db.session import create_engine, create_sessionmaker
from invoiceflow.llm.factory import create_provider
from invoiceflow.llm.prices import load_prices
from invoiceflow.logs import configure_logging
from invoiceflow.prompts import load_prompt
from invoiceflow.settings import Settings
from invoiceflow.storage.s3 import S3Storage
from invoiceflow.worker.housekeeping import SANDBOX_CLEANUP_INTERVAL, run_every, sandbox_cleanup
from invoiceflow.worker.worker import Worker, WorkerConfig

# The prompt the worker extracts with. A new version is a new file and an eval re-run.
EXTRACTION_PROMPT = ("extraction", "v1")

STOP_SIGNALS = (signal.SIGTERM, signal.SIGINT)


def config_from(settings: Settings) -> WorkerConfig:
    return WorkerConfig(
        visibility=timedelta(seconds=settings.job_visibility_seconds),
        retry_base_seconds=settings.job_retry_base_seconds,
        retry_max_seconds=settings.job_retry_max_seconds,
        poll_seconds=settings.worker_poll_seconds,
        checks=settings.check_settings(),
        daily_spend_cap_usd=settings.llm_daily_spend_cap_usd,
    )


def install_stop_handlers(stop: asyncio.Event) -> None:
    """Set `stop` on SIGTERM or SIGINT instead of killing the process mid-job."""
    loop = asyncio.get_running_loop()
    for sig in STOP_SIGNALS:
        loop.add_signal_handler(sig, stop.set)


def remove_stop_handlers() -> None:
    loop = asyncio.get_running_loop()
    for sig in STOP_SIGNALS:
        loop.remove_signal_handler(sig)


async def run_worker(settings: Settings) -> None:
    configure_logging(settings.log_level)
    stop = asyncio.Event()
    async with AsyncExitStack() as stack:
        engine = create_engine(settings)
        stack.push_async_callback(engine.dispose)
        storage = S3Storage.from_settings(settings)
        stack.callback(storage.close)
        provider = create_provider(settings)
        stack.push_async_callback(provider.aclose)

        sessions = create_sessionmaker(engine)
        worker = Worker(
            sessions,
            storage,
            provider,
            load_prompt(*EXTRACTION_PROMPT),
            load_prices(),
            config_from(settings),
        )
        install_stop_handlers(stop)
        stack.callback(remove_stop_handlers)
        await asyncio.gather(
            worker.run(stop),
            run_every(
                stop,
                SANDBOX_CLEANUP_INTERVAL,
                sandbox_cleanup(sessions, storage),
                "sandbox cleanup",
            ),
        )
