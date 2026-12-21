"""The LLM call ledger and the daily spend cap, with a priced fake model."""

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select

from invoiceflow.db.models import Document, DocumentStatus, Job, JobStatus, LlmCall
from invoiceflow.llm.base import LLMUnavailableError, Provider, Usage
from invoiceflow.llm.budget import CallRecord, UnpricedModelError, record_call, spent_today
from invoiceflow.llm.fake import FakeProvider, reply
from invoiceflow.llm.prices import Price
from invoiceflow.prompts import load_prompt
from invoiceflow.storage.memory import MemoryStorage
from invoiceflow.worker.worker import Worker, WorkerConfig
from tests.answers import text
from tests.integration.helpers import Sessions, TestUser, new_user, queue_document

pytestmark = pytest.mark.anyio

PROMPT = load_prompt("extraction", "v1")
# A fake reply has 100 input and 50 output tokens: 0.10 + 0.10 = 0.20 USD a call.
PRICES = {
    "fake-model": Price(
        input_per_million=Decimal(1000),
        output_per_million=Decimal(2000),
        local=False,
        checked="2026-12-21",
        source="test",
    )
}
CALL_COST = Decimal("0.2")
NOON = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)
INVALID = "this is not JSON"


class Clock:
    def __init__(self, now: datetime) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


@pytest.fixture
async def user(sessionmaker: Sessions) -> TestUser:
    return await new_user(sessionmaker, "admin@example.com")


@pytest.fixture
def storage() -> MemoryStorage:
    return MemoryStorage()


def make_worker(
    sessions: Sessions,
    storage: MemoryStorage,
    provider: Provider,
    *,
    cap: Decimal | None,
    clock: Clock,
    prices: dict[str, Price] = PRICES,
) -> Worker:
    config = WorkerConfig(
        visibility=timedelta(minutes=5),
        retry_base_seconds=0,
        retry_max_seconds=0,
        poll_seconds=0.01,
        daily_spend_cap_usd=cap,
    )
    return Worker(sessions, storage, provider, PROMPT, prices, config, rand=lambda: 0.0, now=clock)


async def ledger(sessions: Sessions) -> list[LlmCall]:
    async with sessions() as session:
        return list(await session.scalars(select(LlmCall).order_by(LlmCall.id)))


async def spend(sessions: Sessions, cost: Decimal, at: datetime) -> None:
    """A call made earlier, by this worker or another one."""
    async with sessions() as session:
        await record_call(
            session,
            CallRecord("fake-model", "extraction-v1", 1, "ok", Usage(1, 1), cost, 1.0),
            tenant_id=None,
            document_id=None,
            at=at,
        )
        await session.commit()


async def load(sessions: Sessions, document_id: uuid.UUID) -> tuple[Document, Job]:
    async with sessions() as session:
        document = await session.get_one(Document, document_id)
        job = (await session.scalars(select(Job).where(Job.document_id == document_id))).one()
    return document, job


# The ledger --------------------------------------------------------------------------


async def test_every_call_is_in_the_ledger_also_an_invalid_answer(
    sessionmaker: Sessions, storage: MemoryStorage, user: TestUser
) -> None:
    document_id = await queue_document(sessionmaker, storage, user)
    provider = FakeProvider.from_texts([INVALID, text()])
    worker = make_worker(sessionmaker, storage, provider, cap=None, clock=Clock(NOON))

    assert await worker.run_once() is True

    calls = await ledger(sessionmaker)
    assert [(c.attempt, c.outcome, c.cost_usd) for c in calls] == [
        (1, "invalid", CALL_COST),
        (2, "ok", CALL_COST),
    ]
    for call in calls:
        assert (call.tenant_id, call.document_id) == (user.tenant_id, document_id)
        assert (call.model, call.prompt_id) == ("fake-model", "extraction-v1")
        assert (call.input_tokens, call.output_tokens) == (100, 50)
        assert call.created_at == NOON


async def test_the_calls_of_a_job_that_fails_later_still_count(
    sessionmaker: Sessions, storage: MemoryStorage, user: TestUser
) -> None:
    document_id = await queue_document(sessionmaker, storage, user, max_attempts=1)
    provider = FakeProvider([reply(INVALID), LLMUnavailableError("server down")])
    worker = make_worker(sessionmaker, storage, provider, cap=None, clock=Clock(NOON))

    assert await worker.run_once() is True

    document, job = await load(sessionmaker, document_id)
    assert (document.status, job.status) == (DocumentStatus.FAILED, JobStatus.DEAD)
    assert [(c.outcome, c.cost_usd) for c in await ledger(sessionmaker)] == [("invalid", CALL_COST)]
    async with sessionmaker() as session:
        assert await spent_today(session, NOON) == CALL_COST


async def test_an_unpriced_model_has_no_cost_in_the_ledger(
    sessionmaker: Sessions, storage: MemoryStorage, user: TestUser
) -> None:
    await queue_document(sessionmaker, storage, user)
    provider = FakeProvider.from_texts([text()])
    worker = make_worker(sessionmaker, storage, provider, cap=None, clock=Clock(NOON), prices={})

    assert await worker.run_once() is True

    [call] = await ledger(sessionmaker)
    assert call.cost_usd is None


# The daily cap -----------------------------------------------------------------------


async def test_at_the_cap_the_worker_takes_no_job_until_the_next_utc_day(
    sessionmaker: Sessions, storage: MemoryStorage, user: TestUser
) -> None:
    await spend(sessionmaker, Decimal("1.00"), NOON - timedelta(hours=1))
    document_id = await queue_document(sessionmaker, storage, user)
    provider = FakeProvider.from_texts([text()])
    clock = Clock(NOON)
    worker = make_worker(sessionmaker, storage, provider, cap=Decimal("1.00"), clock=clock)

    assert await worker.run_once() is False

    document, job = await load(sessionmaker, document_id)
    assert (document.status, job.status, job.attempts) == (
        DocumentStatus.QUEUED,
        JobStatus.QUEUED,
        0,
    )
    assert provider.calls == []

    clock.now = datetime(2026, 12, 22, 0, 0, tzinfo=UTC)  # midnight UTC
    assert await worker.run_once() is True

    document, job = await load(sessionmaker, document_id)
    assert document.status == DocumentStatus.NEEDS_REVIEW
    assert len(provider.calls) == 1


async def test_the_cap_counts_every_tenant_and_only_today(
    sessionmaker: Sessions, storage: MemoryStorage, user: TestUser
) -> None:
    other = await new_user(sessionmaker, "admin@other.test", tenant="other")
    yesterday = NOON - timedelta(days=1)
    await spend(sessionmaker, Decimal("5.00"), yesterday)  # does not count today
    await queue_document(sessionmaker, storage, other, title="other")
    await queue_document(sessionmaker, storage, user, title="mine")
    provider = FakeProvider.from_texts([text(), text()])
    worker = make_worker(sessionmaker, storage, provider, cap=CALL_COST, clock=Clock(NOON))

    assert await worker.run_once() is True  # the other tenant's job spends the budget
    assert await worker.run_once() is False  # and this tenant's job waits

    assert len(provider.calls) == 1


async def test_the_last_job_of_the_day_may_go_over_the_cap_by_its_own_cost(
    sessionmaker: Sessions, storage: MemoryStorage, user: TestUser
) -> None:
    for title in ("1", "2", "3"):
        await queue_document(sessionmaker, storage, user, title=title)
    provider = FakeProvider.from_texts([text(), INVALID, text(), text()])
    cap = Decimal("0.30")
    worker = make_worker(sessionmaker, storage, provider, cap=cap, clock=Clock(NOON))

    assert await worker.run_once() is True  # 0.20 spent: below the cap
    assert await worker.run_once() is True  # two calls: 0.60, over it
    assert await worker.run_once() is False

    async with sessionmaker() as session:
        assert await spent_today(session, NOON) == Decimal("0.60")
    assert len(provider.calls) == 3


async def test_without_a_cap_the_worker_never_pauses(
    sessionmaker: Sessions, storage: MemoryStorage, user: TestUser
) -> None:
    await spend(sessionmaker, Decimal("1000"), NOON)
    await queue_document(sessionmaker, storage, user)
    provider = FakeProvider.from_texts([text()])
    worker = make_worker(sessionmaker, storage, provider, cap=None, clock=Clock(NOON))

    assert await worker.run_once() is True


async def test_a_cap_with_an_unpriced_model_stops_the_worker_at_start(
    sessionmaker: Sessions, storage: MemoryStorage
) -> None:
    provider = FakeProvider.from_texts([], model="mystery-model")

    with pytest.raises(UnpricedModelError, match="'mystery-model' has no price"):
        make_worker(sessionmaker, storage, provider, cap=Decimal(1), clock=Clock(NOON))

    # Without a cap the same model runs; its calls just have no cost.
    make_worker(sessionmaker, storage, provider, cap=None, clock=Clock(NOON))
