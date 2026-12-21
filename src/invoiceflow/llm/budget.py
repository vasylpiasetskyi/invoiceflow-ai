"""The daily LLM spend cap: a ledger of calls, today's sum, and whether to pause.

The cap is the operator's budget for the whole instance, so today's spend is summed
over all tenants. That sum is the one query on `llm_calls` without a tenant filter; it
reads cost only, never what a tenant uploaded.

A day is a UTC day. Processing pauses when today's spend reaches the cap and resumes by
itself when the next day starts.
"""

import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, time
from decimal import Decimal
from typing import Literal

from sqlalchemy import func, select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from invoiceflow.db.models import LlmCall
from invoiceflow.llm.base import Usage
from invoiceflow.llm.prices import Price

logger = logging.getLogger(__name__)


class UnpricedModelError(ValueError):
    """A spend cap is set, but the model has no price, so its spend would count as 0."""


@dataclass(frozen=True)
class CallRecord:
    """One LLM call that returned an answer, as the extractor reports it."""

    model: str
    prompt_id: str
    attempt: int
    outcome: str  # ok, invalid, truncated
    usage: Usage
    cost_usd: Decimal | None  # None when the model has no price
    latency_ms: float


def check_priced(model: str, prices: dict[str, Price], cap: Decimal | None) -> None:
    """Refuse a cap the app cannot enforce: without a price, every call costs 'nothing'."""
    if cap is not None and model not in prices:
        raise UnpricedModelError(
            f"LLM_DAILY_SPEND_CAP_USD is set, but model {model!r} has no price in "
            "src/invoiceflow/llm/prices.toml; add its price or unset the cap"
        )


def day_start(now: datetime) -> datetime:
    """Midnight UTC at the start of `now`'s UTC day."""
    return datetime.combine(now.astimezone(UTC).date(), time(0), tzinfo=UTC)


async def record_call(
    session: AsyncSession,
    call: CallRecord,
    *,
    tenant_id: uuid.UUID | None,
    document_id: uuid.UUID | None,
    at: datetime,
) -> None:
    """Add one call to the ledger. The caller commits."""
    session.add(
        LlmCall(
            created_at=at,
            tenant_id=tenant_id,
            document_id=document_id,
            model=call.model,
            prompt_id=call.prompt_id,
            attempt=call.attempt,
            outcome=call.outcome,
            input_tokens=call.usage.input_tokens,
            output_tokens=call.usage.output_tokens,
            cost_usd=call.cost_usd,
            latency_ms=call.latency_ms,
        )
    )
    await session.flush()


async def spent_today(session: AsyncSession, now: datetime) -> Decimal:
    """What all tenants' LLM calls cost since midnight UTC. Unpriced calls count as 0."""
    total = await session.scalar(
        select(func.coalesce(func.sum(LlmCall.cost_usd), 0)).where(
            LlmCall.created_at >= day_start(now)
        )
    )
    return Decimal(total or 0)


async def is_paused(session: AsyncSession, cap: Decimal | None, now: datetime) -> bool:
    """True when a cap is set and today's spend has reached it."""
    if cap is None:
        return False
    return await spent_today(session, now) >= cap


BudgetState = Literal["ok", "paused", "unknown"]


async def budget_state(
    sessions: async_sessionmaker[AsyncSession] | None, cap: Decimal | None, now: datetime
) -> BudgetState:
    """What the pages and /ready show: the same test the worker makes before a claim.

    No cap means "ok" without a query. If the ledger cannot be read (the database is
    down), the state is "unknown"; /ready reports the database itself.
    """
    if cap is None:
        return "ok"
    if sessions is None:
        return "unknown"
    try:
        async with sessions() as session:
            return "paused" if await is_paused(session, cap, now) else "ok"
    except (DBAPIError, OSError):
        logger.warning("cannot read the LLM spend ledger", exc_info=True)
        return "unknown"
