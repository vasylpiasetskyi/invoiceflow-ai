"""The worker: claim a job, extract the invoice, check it, route it, store it, repeat.

One job at a time per process; run more processes to go faster. No database session
is held open while the LLM works: the claim, the document read and the result are
short transactions of their own.

Errors that can pass (LLM server down, timeout, rate limit, storage down) are retried
with exponential backoff and jitter until the job's attempts run out; then the job is
dead and the document failed. Errors that cannot pass (missing file, no text layer)
fail the document at once. An answer still invalid after the extractor's own retry is
not a failure of the file: the document goes to review, where a person types the fields.

Every status change writes an audit event in the same transaction.
"""

import asyncio
import logging
import random
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from invoiceflow.checks import CheckSettings
from invoiceflow.db.models import AuditAction, DocumentStatus, Extraction, JobKind
from invoiceflow.db.repositories import DocumentRepository
from invoiceflow.documents.checking import check_invoice
from invoiceflow.extraction.extractor import ExtractionResult, extract_invoice
from invoiceflow.extraction.pdf_text import PdfTextError, extract_pdf_text
from invoiceflow.llm.base import LLMError, Provider
from invoiceflow.llm.prices import Price
from invoiceflow.prompts import Prompt
from invoiceflow.review import route_document
from invoiceflow.storage.base import ObjectNotFoundError, Storage, StorageError
from invoiceflow.worker.queue import (
    ClaimedJob,
    LostLockError,
    bury_job,
    claim_job,
    complete_job,
    retry_job,
)

logger = logging.getLogger(__name__)


def _utc_today() -> date:
    return datetime.now(UTC).date()


@dataclass(frozen=True)
class WorkerConfig:
    visibility: timedelta
    retry_base_seconds: float
    retry_max_seconds: float
    poll_seconds: float
    checks: CheckSettings = field(default_factory=CheckSettings)


class PermanentError(Exception):
    """The document can never be processed as it is; retrying would not help."""


def backoff_delay(
    attempt: int, *, base: float, cap: float, rand: Callable[[], float] = random.random
) -> timedelta:
    """Delay before the next try: base * 2^(attempt - 1), capped, then 50-100% of it.

    The jitter spreads retries out, so jobs that failed together (the LLM server was
    down) do not all come back at the same moment.
    """
    full = min(cap, base * 2 ** (attempt - 1))
    return timedelta(seconds=full * (0.5 + rand() / 2))


class Worker:
    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        storage: Storage,
        provider: Provider,
        prompt: Prompt,
        prices: dict[str, Price],
        config: WorkerConfig,
        *,
        rand: Callable[[], float] = random.random,
        today: Callable[[], date] = _utc_today,
    ) -> None:
        self._sessions = sessions
        self._storage = storage
        self._provider = provider
        self._prompt = prompt
        self._prices = prices
        self._config = config
        self._rand = rand
        self._today = today  # the reference date of the date checks

    async def run(self, stop: asyncio.Event) -> None:
        """Work until `stop` is set. The job in progress is always finished first."""
        logger.info("worker started", extra={"fields": {"model": self._provider.model}})
        while not stop.is_set():
            try:
                worked = await self.run_once()
            except Exception:  # e.g. the database is down: wait, try again
                logger.exception("worker step failed")
                worked = False
            if not worked:
                with suppress(TimeoutError):
                    await asyncio.wait_for(stop.wait(), self._config.poll_seconds)
        logger.info("worker stopped")

    async def run_once(self) -> bool:
        """Process one due job. Returns False when the queue had none."""
        async with self._sessions() as session:
            job = await claim_job(session, visibility=self._config.visibility)
            if job is None:
                return False
            await DocumentRepository(session, job.tenant_id).change_status(
                job.document_id,
                DocumentStatus.PROCESSING,
                action=AuditAction.PROCESSING_STARTED,
                details={"job_id": str(job.id), "attempt": job.attempts},
            )
            await session.commit()
        _log_job(job, "claimed")
        try:
            await self._process(job)
        except LostLockError:
            # Another worker took the job over after our lock expired; its result wins.
            _log_job(job, "lost lock, result dropped")
        return True

    async def _process(self, job: ClaimedJob) -> None:
        if job.attempts > job.max_attempts:
            # Claimed again after the lock expired on the last attempt: the worker died
            # or hung every time. Stop here rather than loop forever.
            await self._fail(job, "lock expired on the last attempt (worker died or hung)")
            return
        if job.kind != JobKind.EXTRACT:
            await self._fail(job, f"unknown job kind {job.kind!r}")
            return
        try:
            result = await self._extract(job)
        except PermanentError as error:
            await self._fail(job, str(error))
        except (LLMError, StorageError) as error:
            await self._retry_or_fail(job, f"{type(error).__name__}: {error}")
        except Exception as error:  # a bug: keep the worker alive, retry
            logger.exception("unexpected error in job %s", job.id)
            await self._retry_or_fail(job, f"unexpected error: {type(error).__name__}")
        else:
            await self._save(job, result)

    async def _extract(self, job: ClaimedJob) -> ExtractionResult:
        async with self._sessions() as session:
            document = await DocumentRepository(session, job.tenant_id).get(job.document_id)
        if document is None:
            raise PermanentError("document not found")
        try:
            data = await self._storage.get(document.storage_key)
        except ObjectNotFoundError as error:
            raise PermanentError("stored file is missing") from error
        try:
            pdf = await asyncio.to_thread(extract_pdf_text, data)
        except PdfTextError as error:
            raise PermanentError(str(error)) from error
        return await extract_invoice(pdf.text, self._provider, self._prompt, self._prices)

    async def _save(self, job: ClaimedJob, result: ExtractionResult) -> None:
        """Check and route the invoice, store the run and finish the job, in one
        transaction.

        The job change goes first, so a lost lock writes nothing. The checks and the
        new-supplier rule run inside the transaction, under the supplier's advisory lock.
        """
        async with self._sessions() as session:
            extraction = Extraction(
                tenant_id=job.tenant_id,
                document_id=job.document_id,
                error=result.error,
                problems=result.problems,
                model=result.model,
                prompt_id=result.prompt_id,
                attempts=result.attempts,
                input_tokens=result.usage.input_tokens,
                output_tokens=result.usage.output_tokens,
                cost_usd=result.cost_usd,
                latency_ms=result.latency_ms,
            )
            failed_checks: list[str] = []
            await complete_job(session, job)
            if result.invoice is not None:
                checked = await check_invoice(
                    session,
                    tenant_id=job.tenant_id,
                    document_id=job.document_id,
                    invoice=result.invoice,
                    settings=self._config.checks,
                    today=self._today(),
                )
                extraction.invoice = result.invoice.model_dump(mode="json")
                extraction.checks = checked.report.model_dump(mode="json")
                extraction.supplier_key = checked.keys.supplier_key
                extraction.invoice_number_key = checked.keys.invoice_number_key
                extraction.total = checked.keys.total
                extraction.invoice_date = checked.keys.invoice_date
                failed_checks = [str(name) for name in checked.report.failed()]
                routing = route_document(checked.report, supplier_seen=checked.supplier_seen)
            else:
                # Still invalid after the extractor's retry: a person takes over.
                routing = route_document(None, supplier_seen=False, extraction_error=result.error)
            extraction.routing = routing.model_dump(mode="json")
            repo = DocumentRepository(session, job.tenant_id)
            repo.add_extraction(extraction)
            status = DocumentStatus(routing.route)
            await repo.change_status(
                job.document_id,
                status,
                action=AuditAction.ROUTED,
                details={"routing": extraction.routing},
            )
            await session.commit()
        _log_job(
            job,
            status.value,
            failed_checks=failed_checks,
            reasons=[str(reason.code) for reason in routing.reasons],
        )

    async def _retry_or_fail(self, job: ClaimedJob, error: str) -> None:
        if job.last_attempt:
            await self._fail(job, f"gave up after {job.attempts} attempts; last: {error}")
            return
        delay = backoff_delay(
            job.attempts,
            base=self._config.retry_base_seconds,
            cap=self._config.retry_max_seconds,
            rand=self._rand,
        )
        async with self._sessions() as session:
            await retry_job(session, job, error=error, delay=delay)
            await DocumentRepository(session, job.tenant_id).change_status(
                job.document_id,
                DocumentStatus.QUEUED,
                action=AuditAction.RETRY_SCHEDULED,
                details={
                    "attempt": job.attempts,
                    "error": error,
                    "delay_s": round(delay.total_seconds(), 1),
                },
            )
            await session.commit()
        _log_job(job, "retry later", error=error, delay_s=round(delay.total_seconds(), 1))

    async def _fail(self, job: ClaimedJob, error: str) -> None:
        async with self._sessions() as session:
            await bury_job(session, job, error=error)
            await DocumentRepository(session, job.tenant_id).change_status(
                job.document_id,
                DocumentStatus.FAILED,
                action=AuditAction.FAILED,
                details={"error": error},
            )
            await session.commit()
        _log_job(job, "dead", error=error)


def _log_job(job: ClaimedJob, outcome: str, **fields: object) -> None:
    logger.info(
        "job %s",
        outcome,
        extra={
            "fields": {
                "job_id": str(job.id),
                "document_id": str(job.document_id),
                "tenant_id": str(job.tenant_id),
                "attempt": job.attempts,
                **fields,
            }
        },
    )
