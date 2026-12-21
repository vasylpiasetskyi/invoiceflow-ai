"""The worker's timed chores: the sandbox cleanup covers every tenant table, and the
timer keeps running through a failing step until it is stopped."""

import asyncio
from datetime import timedelta

import pytest

from invoiceflow.db.base import Base
from invoiceflow.db.models import LlmCall
from invoiceflow.demo.sandbox import TENANT_TABLES
from invoiceflow.worker.housekeeping import run_every


def test_sandbox_cleanup_deletes_from_every_table_with_tenant_rows() -> None:
    # A new tenant table must be added to TENANT_TABLES, or a sandbox's rows in it
    # would stay behind (or block deleting the tenant).
    with_tenant = {t.name for t in Base.metadata.sorted_tables if "tenant_id" in t.c}
    cleaned = {table.__tablename__ for table in TENANT_TABLES}

    assert with_tenant - cleaned == {LlmCall.__tablename__}  # the ledger keeps its rows
    assert cleaned <= with_tenant


@pytest.mark.anyio
async def test_run_every_repeats_survives_a_failure_and_stops(
    caplog: pytest.LogCaptureFixture,
) -> None:
    stop = asyncio.Event()
    calls = 0

    async def step() -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("storage down")
        if calls == 3:
            stop.set()

    await asyncio.wait_for(run_every(stop, timedelta(milliseconds=1), step, "chore"), 5)

    assert calls == 3
    assert "chore failed" in caplog.text


@pytest.mark.anyio
async def test_run_every_runs_at_once_then_waits_the_interval() -> None:
    stop = asyncio.Event()
    calls = 0

    async def step() -> None:
        nonlocal calls
        calls += 1

    task = asyncio.create_task(run_every(stop, timedelta(hours=1), step, "chore"))
    await asyncio.sleep(0.05)
    stop.set()
    await asyncio.wait_for(task, 5)

    assert calls == 1
