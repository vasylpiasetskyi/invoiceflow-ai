"""The budget state without a database: no cap, no ledger, an unreachable ledger."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, cast

import pytest

from invoiceflow.llm.budget import budget_state, day_start

pytestmark = pytest.mark.anyio

NOW = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)


async def test_no_cap_is_ok_without_touching_the_database() -> None:
    assert await budget_state(None, None, NOW) == "ok"


async def test_a_cap_without_a_database_is_unknown() -> None:
    assert await budget_state(None, Decimal(1), NOW) == "unknown"


async def test_an_unreachable_ledger_is_unknown_not_an_error() -> None:
    @asynccontextmanager
    async def broken() -> AsyncIterator[Any]:
        raise OSError("connection refused")
        yield  # pragma: no cover

    assert await budget_state(cast(Any, broken), Decimal(1), NOW) == "unknown"


def test_the_day_starts_at_midnight_utc_whatever_the_clock_zone() -> None:
    kyiv = timezone(timedelta(hours=2))
    late_evening_utc = datetime(2026, 12, 22, 1, 30, tzinfo=kyiv)  # 23:30 UTC on the 21st

    assert day_start(late_evening_utc) == datetime(2026, 12, 21, tzinfo=UTC)
    assert day_start(NOW) == datetime(2026, 12, 21, tzinfo=UTC)
