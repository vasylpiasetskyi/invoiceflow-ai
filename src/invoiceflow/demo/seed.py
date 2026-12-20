"""The demo tenant: synthetic invoices with the recorded answers of one eval run.

`invoiceflow seed-demo` loads every invoice of the synthetic dataset into the tenant
`demo`, in dataset order. Each PDF is uploaded like any other (storage, document row,
audit event), but instead of a job for the worker, its extraction is the answer the
model gave in a committed eval run, with that run's tokens and latency. The checks and
routing then run with the worker's own code (`store_result`). No LLM is called, so the
demo is free, needs no GPU and comes out the same every time.

New suppliers: the app keeps a supplier's invoices in review until a person approves
one. In a fresh demo nobody has, so the seed acts as a reviewer in one case only: when
a supplier's invoice goes to review for no reason but "new supplier" (every check
passed), the seed user approves it, and its audit event says so. Every other invoice
keeps the route the app gave it.
"""

import asyncio
import json
import uuid
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from pathlib import Path

from pydantic import BaseModel, ConfigDict
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from invoiceflow.checks import CheckSettings
from invoiceflow.db.models import AuditAction, Document, DocumentStatus, Role, Tenant, User
from invoiceflow.db.repositories import DocumentRepository
from invoiceflow.documents.processing import store_result
from invoiceflow.documents.review import approve_document
from invoiceflow.documents.upload import UploadLimits, upload_document
from invoiceflow.extraction.extractor import ExtractionResult
from invoiceflow.extraction.schema import Invoice
from invoiceflow.llm.base import Usage
from invoiceflow.masterdata.importer import import_master_data, read_master_data
from invoiceflow.review import ReasonCode
from invoiceflow.storage.base import Storage, tenant_documents_prefix

DEMO_TENANT = "demo"
VISITOR_EMAIL = "visitor@demo.invalid"  # the read-only user behind "View demo"
SEED_EMAIL = "seed@demo.invalid"  # uploads the invoices and approves new suppliers
# The date checks run as on this day, the reference date of the eval report on dataset
# v1, so the demo's check results are the report's.
REFERENCE_DATE = date(2026, 7, 1)
SEED_APPROVAL = (
    "Approved by the demo seed: the first invoice from this supplier, and every check passed."
)

Sessions = async_sessionmaker[AsyncSession]


class SeedError(Exception):
    """The demo data is missing or does not fit together."""


class RecordedAnswer(BaseModel):
    """One line of an eval run file (`evals/runs/*.jsonl`): what the model answered."""

    model_config = ConfigDict(extra="ignore")

    doc_id: str
    model: str
    prompt_version: str
    invoice: Invoice | None
    attempts: int
    input_tokens: int
    output_tokens: int
    latency_ms: float
    cost_usd: Decimal | None = None
    error: str | None = None
    validation_problems: list[str] = []

    def result(self) -> ExtractionResult:
        return ExtractionResult(
            invoice=self.invoice,
            model=self.model,
            prompt_id=self.prompt_version,
            attempts=self.attempts,
            usage=Usage(self.input_tokens, self.output_tokens),
            latency_ms=self.latency_ms,
            cost_usd=self.cost_usd,
            error=self.error,
            problems=self.validation_problems,
        )


@dataclass(frozen=True)
class DemoUsers:
    tenant_id: uuid.UUID
    seed_id: uuid.UUID
    visitor_id: uuid.UUID


@dataclass(frozen=True)
class SeedReport:
    loaded: int  # documents loaded by this run (0 when skipped)
    deleted: int  # documents removed by --reset
    skipped: bool  # the tenant already had documents and --reset was not given
    statuses: dict[str, int]  # the tenant's documents by status afterwards


def load_answers(run_file: Path) -> dict[str, RecordedAnswer]:
    answers: dict[str, RecordedAnswer] = {}
    for number, line in enumerate(run_file.read_text().splitlines(), start=1):
        if not line.strip():
            continue
        try:
            answer = RecordedAnswer.model_validate(json.loads(line))
        except ValueError as error:
            raise SeedError(f"{run_file}:{number}: not a recorded answer: {error}") from error
        answers[answer.doc_id] = answer
    return answers


async def ensure_demo_users(session: AsyncSession) -> DemoUsers:
    """The demo tenant and its two users (no password, no API key). The caller commits."""
    tenant = await session.scalar(select(Tenant).where(Tenant.name == DEMO_TENANT))
    if tenant is None:
        tenant = Tenant(name=DEMO_TENANT)
        session.add(tenant)
        await session.flush()
    ids: dict[str, uuid.UUID] = {}
    for email, role in ((SEED_EMAIL, Role.ADMIN), (VISITOR_EMAIL, Role.VIEWER)):
        user = await session.scalar(select(User).where(User.email == email))
        if user is None:
            user = User(tenant_id=tenant.id, email=email, role=role)
            session.add(user)
            await session.flush()
        elif user.tenant_id != tenant.id or user.role != role:
            raise SeedError(f"{email} exists, but not as the demo tenant's {role}")
        ids[email] = user.id
    return DemoUsers(tenant.id, ids[SEED_EMAIL], ids[VISITOR_EMAIL])


async def _document_count(session: AsyncSession, tenant_id: uuid.UUID) -> int:
    count = await session.scalar(
        select(func.count()).select_from(Document).where(Document.tenant_id == tenant_id)
    )
    return count or 0


async def _statuses(session: AsyncSession, tenant_id: uuid.UUID) -> dict[str, int]:
    rows = await session.execute(
        select(Document.status, func.count())
        .where(Document.tenant_id == tenant_id)
        .group_by(Document.status)
    )
    return dict(sorted((status, count) for status, count in rows))


async def _reset(sessions: Sessions, storage: Storage, tenant_id: uuid.UUID) -> int:
    """Delete the tenant's documents (with their extractions, jobs, audit events and
    corrections) and every stored file under its prefix."""
    async with sessions() as session:
        deleted = await _document_count(session, tenant_id)
        await session.execute(delete(Document).where(Document.tenant_id == tenant_id))
        await session.commit()
    for stored in await storage.list_objects(tenant_documents_prefix(tenant_id)):
        await storage.delete(stored.key)
    return deleted


async def seed_demo(
    sessions: Sessions,
    storage: Storage,
    *,
    dataset_dir: Path,
    run_file: Path,
    limits: UploadLimits,
    checks: CheckSettings,
    reset: bool = False,
) -> SeedReport:
    """Load the demo tenant. Without `reset`, a tenant that has documents is left alone."""
    documents_dir = dataset_dir / "documents"
    pdfs = sorted(documents_dir.glob("*.pdf"))
    if not pdfs:
        raise SeedError(f"no PDFs in {documents_dir}")
    answers = load_answers(run_file)
    missing = [pdf.name for pdf in pdfs if pdf.stem not in answers]
    if missing:
        raise SeedError(f"{run_file} has no answer for {', '.join(missing[:5])}")
    master = read_master_data(dataset_dir / "suppliers.json", dataset_dir / "purchase_orders.json")

    async with sessions() as session:
        users = await ensure_demo_users(session)
        await session.commit()
        existing = await _document_count(session, users.tenant_id)
    if existing and not reset:
        async with sessions() as session:
            statuses = await _statuses(session, users.tenant_id)
        return SeedReport(loaded=0, deleted=0, skipped=True, statuses=statuses)

    deleted = await _reset(sessions, storage, users.tenant_id) if reset else 0
    async with sessions() as session:
        await import_master_data(session, users.tenant_id, master)
        await session.commit()

    for pdf in pdfs:
        await _load(sessions, storage, users, pdf, answers[pdf.stem], run_file, limits, checks)

    async with sessions() as session:
        statuses = await _statuses(session, users.tenant_id)
    return SeedReport(loaded=len(pdfs), deleted=deleted, skipped=False, statuses=statuses)


async def _load(
    sessions: Sessions,
    storage: Storage,
    users: DemoUsers,
    pdf: Path,
    answer: RecordedAnswer,
    run_file: Path,
    limits: UploadLimits,
    checks: CheckSettings,
) -> None:
    async with sessions() as session:
        upload = await upload_document(
            session,
            storage,
            tenant_id=users.tenant_id,
            user_id=users.seed_id,
            data=await asyncio.to_thread(pdf.read_bytes),
            filename=pdf.name,
            limits=limits,
            enqueue=False,
        )
        document_id = upload.document.id
        await DocumentRepository(session, users.tenant_id).change_status(
            document_id,
            DocumentStatus.PROCESSING,
            action=AuditAction.PROCESSING_STARTED,
            details={"recorded_answer": run_file.name, "model": answer.model},
        )
        stored = await store_result(
            session,
            tenant_id=users.tenant_id,
            document_id=document_id,
            result=answer.result(),
            checks=checks,
            today=REFERENCE_DATE,
        )
        await session.commit()

    if stored.status is DocumentStatus.NEEDS_REVIEW and [
        reason.code for reason in stored.routing.reasons
    ] == [ReasonCode.NEW_SUPPLIER]:
        async with sessions() as session:
            await approve_document(
                session,
                tenant_id=users.tenant_id,
                document_id=document_id,
                actor_id=users.seed_id,
                comment=SEED_APPROVAL,
            )
