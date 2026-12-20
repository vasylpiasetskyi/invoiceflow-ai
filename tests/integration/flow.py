"""Shared setup for integration tests that run the worker: a vendor master the sample
answer matches, a worker with a fake LLM, and readers for what it stored."""

import uuid
from datetime import date, timedelta
from typing import Any

import pytest
from sqlalchemy import select

from invoiceflow.db.models import AuditAction, AuditEvent, Document, DocumentStatus, Extraction
from invoiceflow.db.repositories import DocumentRepository
from invoiceflow.llm.fake import FakeProvider
from invoiceflow.masterdata.importer import import_master_data, parse_master_data
from invoiceflow.prompts import load_prompt
from invoiceflow.storage.memory import MemoryStorage
from invoiceflow.worker.worker import Worker, WorkerConfig
from tests.answers import answer, text
from tests.integration.helpers import Sessions, TestUser, queue_document

PROMPT = load_prompt("extraction", "v1")
CONFIG = WorkerConfig(
    visibility=timedelta(minutes=5), retry_base_seconds=0, retry_max_seconds=0, poll_seconds=0.01
)
TODAY = date(2026, 6, 1)  # a week after the sample answer's invoice date
SUPPLIER_KEY = "code:sup-c"

# The vendor master the sample answer (tests/answers.py) matches.
SUPPLIERS = [
    {
        "supplier_id": "sup-c",
        "name": "Corrisand Cleaning GmbH",
        "tax_id": "DE218401107",
        "currency": "EUR",
    }
]
ORDERS = [
    {
        "po_number": "PO-2026-07042",
        "supplier_id": "sup-c",
        "order_date": "2026-05-10",
        "currency": "EUR",
        "lines": [
            {
                "description": "Carpet deep clean per room, large",
                "quantity": "2",
                "unit_price": "99.93",
            }
        ],
    }
]


async def load_vendor_master(sessions: Sessions, user: TestUser) -> None:
    async with sessions() as session:
        await import_master_data(session, user.tenant_id, parse_master_data(SUPPLIERS, ORDERS))
        await session.commit()


def make_worker(sessions: Sessions, storage: MemoryStorage, provider: Any) -> Worker:
    return Worker(sessions, storage, provider, PROMPT, {}, CONFIG, today=lambda: TODAY)


async def process(
    sessions: Sessions, storage: MemoryStorage, user: TestUser, title: str, **changes: Any
) -> uuid.UUID:
    """Upload a document and let the worker extract `changes` applied to the sample."""
    document_id = await queue_document(sessions, storage, user, title=title)
    provider = FakeProvider.from_texts([text(**changes)])
    assert await make_worker(sessions, storage, provider).run_once() is True
    return document_id


async def latest(sessions: Sessions, document_id: uuid.UUID) -> Extraction:
    async with sessions() as session:
        return (
            await session.scalars(
                select(Extraction)
                .where(Extraction.document_id == document_id)
                .order_by(Extraction.created_at.desc())
            )
        ).first() or pytest.fail("no extraction")


def outcomes(extraction: Extraction) -> dict[str, str]:
    assert extraction.checks is not None
    return {result["name"]: result["outcome"] for result in extraction.checks["results"]}


def reasons(extraction: Extraction, name: str) -> list[str]:
    assert extraction.checks is not None
    [result] = [r for r in extraction.checks["results"] if r["name"] == name]
    return list(result["reasons"])


# The sample invoice with another number and total: not a duplicate of the sample.
ANOTHER_INVOICE: dict[str, Any] = {
    "invoice_number": "1613",
    "line_items": [{**answer()["line_items"][0], "quantity": 1, "amount": 99.93}],
    "subtotal_amount": 99.93,
    "tax_amount": 7.00,
    "total_amount": 106.93,
}


async def status_of(sessions: Sessions, document_id: uuid.UUID) -> DocumentStatus:
    async with sessions() as session:
        return DocumentStatus((await session.get_one(Document, document_id)).status)


async def events(sessions: Sessions, user: TestUser, document_id: uuid.UUID) -> list[AuditEvent]:
    async with sessions() as session:
        return await DocumentRepository(session, user.tenant_id).events(document_id)


def trail(found: list[AuditEvent]) -> list[tuple[str, str | None, str]]:
    return [(event.action, event.status_before, event.status_after) for event in found]


def route_codes(extraction: Extraction) -> list[str]:
    assert extraction.routing is not None
    return [reason["code"] for reason in extraction.routing["reasons"]]


async def review(
    sessions: Sessions, user: TestUser, document_id: uuid.UUID, decision: DocumentStatus
) -> None:
    """What a reviewer's decision does to the status (the endpoints come later)."""
    action = AuditAction.APPROVED if decision is DocumentStatus.APPROVED else AuditAction.REJECTED
    async with sessions() as session:
        before = await DocumentRepository(session, user.tenant_id).change_status(
            document_id,
            decision,
            action=action,
            actor_id=user.user_id,
            only_from={DocumentStatus.NEEDS_REVIEW},
        )
        await session.commit()
    assert before is DocumentStatus.NEEDS_REVIEW
