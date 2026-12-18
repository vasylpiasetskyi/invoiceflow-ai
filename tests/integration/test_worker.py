"""The queue and the worker on a real Postgres, with fake LLM providers."""

import asyncio
import signal
import uuid
from collections.abc import Sequence
from datetime import datetime, timedelta

import pytest
from sqlalchemy import func, select
from sqlalchemy import text as text_sql

from invoiceflow.db.models import Document, DocumentStatus, Extraction, Job, JobStatus
from invoiceflow.documents.upload import UploadLimits, upload_document
from invoiceflow.llm.base import JsonSchema, LLMResponse, LLMUnavailableError, Message, Provider
from invoiceflow.llm.fake import FakeProvider, reply
from invoiceflow.prompts import load_prompt
from invoiceflow.storage.memory import MemoryStorage
from invoiceflow.worker.main import install_stop_handlers, remove_stop_handlers
from invoiceflow.worker.queue import claim_job
from invoiceflow.worker.worker import Worker, WorkerConfig
from tests.answers import text
from tests.integration.helpers import Sessions, TestUser, new_user
from tests.pdfs import make_pdf, make_text_pdf

pytestmark = pytest.mark.anyio

PROMPT = load_prompt("extraction", "v1")
# No delay between retries, so a test can run every attempt at once.
CONFIG = WorkerConfig(
    visibility=timedelta(minutes=5), retry_base_seconds=0, retry_max_seconds=0, poll_seconds=0.01
)
EXPIRED_AT_ONCE = WorkerConfig(
    visibility=timedelta(0), retry_base_seconds=0, retry_max_seconds=0, poll_seconds=0.01
)


class AnswerProvider:
    """Answers every call with a valid invoice, after a short pause."""

    model = "fake-model"

    def __init__(self, delay: float = 0.0) -> None:
        self.delay = delay
        self.calls = 0

    async def complete(
        self,
        messages: Sequence[Message],
        *,
        json_schema: JsonSchema | None = None,
        schema_name: str = "output",
    ) -> LLMResponse:
        self.calls += 1
        await asyncio.sleep(self.delay)
        return reply(text())

    async def aclose(self) -> None:
        pass


class GatedProvider(AnswerProvider):
    """Holds its answer until the test releases it."""

    def __init__(self, invoice_number: str = "1612") -> None:
        super().__init__()
        self.invoice_number = invoice_number
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def complete(
        self,
        messages: Sequence[Message],
        *,
        json_schema: JsonSchema | None = None,
        schema_name: str = "output",
    ) -> LLMResponse:
        self.calls += 1
        self.started.set()
        await self.release.wait()
        return reply(text(invoice_number=self.invoice_number))


@pytest.fixture
async def user(sessionmaker: Sessions) -> TestUser:
    return await new_user(sessionmaker, "admin@example.com")


@pytest.fixture
def storage() -> MemoryStorage:
    return MemoryStorage()


async def queue_document(
    sessions: Sessions,
    storage: MemoryStorage,
    user: TestUser,
    *,
    title: str = "1612",
    data: bytes | None = None,
    max_attempts: int = 5,
) -> uuid.UUID:
    pdf = data if data is not None else make_text_pdf(["INVOICE", f"Invoice number: {title}"])
    async with sessions() as session:
        result = await upload_document(
            session,
            storage,
            tenant_id=user.tenant_id,
            user_id=user.user_id,
            data=pdf,
            filename="invoice.pdf",
            limits=UploadLimits(max_bytes=5_000_000, max_pages=10, job_max_attempts=max_attempts),
        )
    return result.document.id


def make_worker(
    sessions: Sessions,
    storage: MemoryStorage,
    provider: Provider,
    config: WorkerConfig = CONFIG,
) -> Worker:
    return Worker(sessions, storage, provider, PROMPT, {}, config, rand=lambda: 0.0)


async def load(sessions: Sessions, document_id: uuid.UUID) -> tuple[Document, Job]:
    async with sessions() as session:
        document = await session.get_one(Document, document_id)
        job = (await session.scalars(select(Job).where(Job.document_id == document_id))).one()
    return document, job


async def extractions(sessions: Sessions, document_id: uuid.UUID) -> list[Extraction]:
    async with sessions() as session:
        return list(
            await session.scalars(select(Extraction).where(Extraction.document_id == document_id))
        )


async def db_now(sessions: Sessions) -> datetime:
    async with sessions() as session:
        now = await session.scalar(select(func.now()))
    assert now is not None
    return now


async def drain(worker: Worker) -> None:
    while await worker.run_once():
        pass


# The normal path ---------------------------------------------------------------------


async def test_a_queued_document_is_extracted(
    sessionmaker: Sessions, storage: MemoryStorage, user: TestUser
) -> None:
    document_id = await queue_document(sessionmaker, storage, user)
    provider = FakeProvider.from_texts([text()])
    worker = make_worker(sessionmaker, storage, provider)

    assert await worker.run_once() is True
    assert await worker.run_once() is False  # nothing left

    document, job = await load(sessionmaker, document_id)
    assert document.status == DocumentStatus.EXTRACTED
    assert (job.status, job.attempts, job.lock_token, job.locked_until, job.last_error) == (
        JobStatus.DONE,
        1,
        None,
        None,
        None,
    )
    [extraction] = await extractions(sessionmaker, document_id)
    assert extraction.tenant_id == user.tenant_id
    assert extraction.invoice is not None
    assert extraction.invoice["invoice_number"] == "1612"
    assert (extraction.model, extraction.prompt_id, extraction.attempts) == (
        "fake-model",
        "extraction-v1",
        1,
    )
    assert extraction.error is None
    # The model was given the PDF's text, read from storage.
    assert "Invoice number: 1612" in provider.calls[0].messages[-1].content


# No double processing ----------------------------------------------------------------


async def test_concurrent_claims_take_different_jobs(
    sessionmaker: Sessions, storage: MemoryStorage, user: TestUser
) -> None:
    first = await queue_document(sessionmaker, storage, user, title="1")
    second = await queue_document(sessionmaker, storage, user, title="2")

    # Three open transactions at once: a locked job is skipped, not waited for.
    async with sessionmaker() as a, sessionmaker() as b, sessionmaker() as c:
        for session in (b, c):
            # If a claim ever waited for a locked row, fail fast instead of hanging.
            await session.execute(text_sql("SET LOCAL lock_timeout = '2s'"))
        claim_a = await claim_job(a, visibility=timedelta(minutes=5))
        claim_b = await claim_job(b, visibility=timedelta(minutes=5))
        claim_c = await claim_job(c, visibility=timedelta(minutes=5))

    assert claim_a is not None
    assert claim_b is not None
    assert {claim_a.document_id, claim_b.document_id} == {first, second}
    assert claim_c is None


async def test_two_workers_never_process_a_job_twice(
    sessionmaker: Sessions, storage: MemoryStorage, user: TestUser
) -> None:
    documents = [await queue_document(sessionmaker, storage, user, title=str(n)) for n in range(8)]
    provider = AnswerProvider(delay=0.01)
    workers = [make_worker(sessionmaker, storage, provider) for _ in range(2)]

    await asyncio.gather(*(drain(worker) for worker in workers))

    assert provider.calls == len(documents)
    for document_id in documents:
        document, job = await load(sessionmaker, document_id)
        assert document.status == DocumentStatus.EXTRACTED
        assert (job.status, job.attempts) == (JobStatus.DONE, 1)
        assert len(await extractions(sessionmaker, document_id)) == 1


# Retries and the dead letter ---------------------------------------------------------


async def test_a_failing_provider_retries_then_the_job_is_dead(
    sessionmaker: Sessions, storage: MemoryStorage, user: TestUser
) -> None:
    document_id = await queue_document(sessionmaker, storage, user, max_attempts=3)
    provider = FakeProvider([LLMUnavailableError("server down")] * 3)
    worker = make_worker(sessionmaker, storage, provider)

    assert await worker.run_once() is True
    document, job = await load(sessionmaker, document_id)
    assert document.status == DocumentStatus.QUEUED  # waiting for its retry
    assert (job.status, job.attempts) == (JobStatus.QUEUED, 1)
    assert job.last_error == "LLMUnavailableError: server down"

    await drain(worker)

    document, job = await load(sessionmaker, document_id)
    assert document.status == DocumentStatus.FAILED
    assert (job.status, job.attempts, job.lock_token) == (JobStatus.DEAD, 3, None)
    assert job.last_error == "gave up after 3 attempts; last: LLMUnavailableError: server down"
    assert len(provider.calls) == 3
    assert await extractions(sessionmaker, document_id) == []


async def test_a_retry_waits_for_its_backoff(
    sessionmaker: Sessions, storage: MemoryStorage, user: TestUser
) -> None:
    await queue_document(sessionmaker, storage, user)
    config = WorkerConfig(
        visibility=timedelta(minutes=5),
        retry_base_seconds=60,
        retry_max_seconds=600,
        poll_seconds=0.01,
    )
    provider = FakeProvider([LLMUnavailableError("server down")])
    worker = make_worker(sessionmaker, storage, provider, config)

    assert await worker.run_once() is True
    assert await worker.run_once() is False  # not due yet

    async with sessionmaker() as session:
        job = (await session.scalars(select(Job))).one()
    wait = (job.run_after - await db_now(sessionmaker)).total_seconds()
    assert 25 < wait <= 30  # 60 s base, the lowest jitter (50%)


# Fencing -----------------------------------------------------------------------------


async def test_an_expired_lock_is_taken_over_and_the_old_result_is_dropped(
    sessionmaker: Sessions, storage: MemoryStorage, user: TestUser
) -> None:
    document_id = await queue_document(sessionmaker, storage, user)
    slow = GatedProvider(invoice_number="from-the-slow-worker")
    slow_worker = make_worker(sessionmaker, storage, slow, EXPIRED_AT_ONCE)

    slow_run = asyncio.create_task(slow_worker.run_once())
    await asyncio.wait_for(slow.started.wait(), 5)

    # The slow worker's lock has expired: another worker takes the job over.
    fast = GatedProvider(invoice_number="from-the-fast-worker")
    fast_run = asyncio.create_task(make_worker(sessionmaker, storage, fast).run_once())
    await asyncio.wait_for(fast.started.wait(), 5)

    # The slow worker finishes first, while the job is still running under the new lock:
    # only the lock token tells the two apart, and its result must not be stored.
    slow.release.set()
    assert await asyncio.wait_for(slow_run, 5) is True
    assert await extractions(sessionmaker, document_id) == []

    fast.release.set()
    assert await asyncio.wait_for(fast_run, 5) is True

    document, job = await load(sessionmaker, document_id)
    assert document.status == DocumentStatus.EXTRACTED
    assert (job.status, job.attempts) == (JobStatus.DONE, 2)
    [extraction] = await extractions(sessionmaker, document_id)
    assert extraction.invoice is not None
    assert extraction.invoice["invoice_number"] == "from-the-fast-worker"


async def test_a_lock_that_expires_on_the_last_attempt_fails_the_document(
    sessionmaker: Sessions, storage: MemoryStorage, user: TestUser
) -> None:
    document_id = await queue_document(sessionmaker, storage, user, max_attempts=1)
    hung = GatedProvider()
    hung_run = asyncio.create_task(
        make_worker(sessionmaker, storage, hung, EXPIRED_AT_ONCE).run_once()
    )
    await asyncio.wait_for(hung.started.wait(), 5)

    unused = FakeProvider([])
    assert await make_worker(sessionmaker, storage, unused).run_once() is True
    hung.release.set()
    await asyncio.wait_for(hung_run, 5)

    document, job = await load(sessionmaker, document_id)
    assert document.status == DocumentStatus.FAILED
    assert (job.status, job.attempts) == (JobStatus.DEAD, 2)
    assert job.last_error is not None
    assert "lock expired on the last attempt" in job.last_error
    assert unused.calls == []
    assert await extractions(sessionmaker, document_id) == []


# Permanent errors --------------------------------------------------------------------


async def test_an_answer_invalid_after_the_retry_fails_at_once(
    sessionmaker: Sessions, storage: MemoryStorage, user: TestUser
) -> None:
    document_id = await queue_document(sessionmaker, storage, user)
    provider = FakeProvider.from_texts(["not json", "still not json"])

    await make_worker(sessionmaker, storage, provider).run_once()

    document, job = await load(sessionmaker, document_id)
    assert document.status == DocumentStatus.FAILED
    assert (job.status, job.attempts, job.last_error) == (
        JobStatus.DEAD,
        1,
        "invalid answer: invalid",
    )
    # The failed run is kept, with its cost and why it failed.
    [extraction] = await extractions(sessionmaker, document_id)
    assert (extraction.invoice, extraction.error, extraction.attempts) == (None, "invalid", 2)
    assert extraction.problems


async def test_a_pdf_without_text_fails_at_once_without_an_llm_call(
    sessionmaker: Sessions, storage: MemoryStorage, user: TestUser
) -> None:
    document_id = await queue_document(sessionmaker, storage, user, data=make_pdf())
    provider = FakeProvider([])

    await make_worker(sessionmaker, storage, provider).run_once()

    document, job = await load(sessionmaker, document_id)
    assert document.status == DocumentStatus.FAILED
    assert (job.status, job.attempts) == (JobStatus.DEAD, 1)
    assert job.last_error is not None
    assert "no text layer" in job.last_error
    assert provider.calls == []


async def test_a_missing_stored_file_fails_at_once(
    sessionmaker: Sessions, storage: MemoryStorage, user: TestUser
) -> None:
    document_id = await queue_document(sessionmaker, storage, user)
    document, _ = await load(sessionmaker, document_id)
    await storage.delete(document.storage_key)

    await make_worker(sessionmaker, storage, FakeProvider([])).run_once()

    document, job = await load(sessionmaker, document_id)
    assert document.status == DocumentStatus.FAILED
    assert (job.status, job.last_error) == (JobStatus.DEAD, "stored file is missing")


# Graceful shutdown -------------------------------------------------------------------


async def test_sigterm_finishes_the_current_job_then_stops(
    sessionmaker: Sessions, storage: MemoryStorage, user: TestUser
) -> None:
    current = await queue_document(sessionmaker, storage, user, title="current")
    waiting = await queue_document(sessionmaker, storage, user, title="waiting")
    provider = GatedProvider()
    worker = make_worker(sessionmaker, storage, provider)

    stop = asyncio.Event()
    install_stop_handlers(stop)
    try:
        run = asyncio.create_task(worker.run(stop))
        await asyncio.wait_for(provider.started.wait(), 5)

        signal.raise_signal(signal.SIGTERM)
        await asyncio.sleep(0.05)
        assert stop.is_set()
        assert not run.done()  # still working on the current job

        provider.release.set()
        await asyncio.wait_for(run, 5)
    finally:
        remove_stop_handlers()

    assert provider.calls == 1
    statuses = {(await load(sessionmaker, d))[0].status for d in (current, waiting)}
    assert statuses == {DocumentStatus.EXTRACTED, DocumentStatus.QUEUED}
