"""Business checks in the worker and the API, on a real Postgres with a fake LLM."""

import asyncio
import csv
import io
import uuid
from collections.abc import Iterator
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, update

from invoiceflow.api.app import create_app
from invoiceflow.db.models import Document, DocumentStatus, Extraction, Job, JobStatus
from invoiceflow.db.repositories import DocumentRepository
from invoiceflow.llm.fake import FakeProvider
from invoiceflow.masterdata.importer import import_master_data, parse_master_data
from invoiceflow.prompts import load_prompt
from invoiceflow.settings import Settings
from invoiceflow.storage.memory import MemoryStorage
from invoiceflow.worker.worker import Worker, WorkerConfig
from tests.answers import answer, text
from tests.integration.helpers import GatedProvider, Sessions, TestUser, new_user, queue_document

pytestmark = pytest.mark.anyio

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


@pytest.fixture
async def user(sessionmaker: Sessions) -> TestUser:
    user = await new_user(sessionmaker, "admin@example.com")
    await load_vendor_master(sessionmaker, user)
    return user


async def load_vendor_master(sessions: Sessions, user: TestUser) -> None:
    async with sessions() as session:
        await import_master_data(session, user.tenant_id, parse_master_data(SUPPLIERS, ORDERS))
        await session.commit()


@pytest.fixture
def storage() -> MemoryStorage:
    return MemoryStorage()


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


# Stored with the extraction ----------------------------------------------------------


async def test_a_clean_invoice_passes_every_check_and_stores_its_keys(
    sessionmaker: Sessions, storage: MemoryStorage, user: TestUser
) -> None:
    document_id = await process(sessionmaker, storage, user, "clean")

    extraction = await latest(sessionmaker, document_id)
    assert extraction.checks is not None
    assert extraction.checks["version"] == "checks-v1"
    assert outcomes(extraction) == {
        "required_fields": "passed",
        "arithmetic": "passed",
        "date_sanity": "passed",
        "po_match": "passed",
        "duplicate": "passed",
    }
    assert (
        extraction.supplier_key,
        extraction.invoice_number_key,
        extraction.total,
        extraction.invoice_date,
    ) == (SUPPLIER_KEY, "1612", Decimal("213.85"), date(2026, 5, 24))


async def test_a_wrong_total_fails_arithmetic_and_the_document_is_still_extracted(
    sessionmaker: Sessions, storage: MemoryStorage, user: TestUser
) -> None:
    document_id = await process(sessionmaker, storage, user, "wrong", total_amount=223.85)

    extraction = await latest(sessionmaker, document_id)
    assert outcomes(extraction)["arithmetic"] == "failed"
    assert reasons(extraction, "arithmetic") == [
        "total 223.85 is not subtotal 199.86 + tax 13.99 = 213.85"
    ]
    async with sessionmaker() as session:
        document = await session.get_one(Document, document_id)
    assert document.status == DocumentStatus.EXTRACTED  # routing on checks is M5


async def test_a_price_above_the_po_fails_po_match(
    sessionmaker: Sessions, storage: MemoryStorage, user: TestUser
) -> None:
    lines = [{**answer()["line_items"][0], "unit_price": 109.92, "amount": 219.84}]
    document_id = await process(
        sessionmaker,
        storage,
        user,
        "price",
        line_items=lines,
        subtotal_amount=219.84,
        tax_amount=15.39,
        total_amount=235.23,
    )

    extraction = await latest(sessionmaker, document_id)
    assert reasons(extraction, "po_match") == [
        "line 1 unit price 109.92 is 10.0% above the PO price 99.93"
    ]


async def test_a_failed_extraction_has_no_checks(
    sessionmaker: Sessions, storage: MemoryStorage, user: TestUser
) -> None:
    document_id = await queue_document(sessionmaker, storage, user)
    provider = FakeProvider.from_texts(["not json", "still not json"])
    await make_worker(sessionmaker, storage, provider).run_once()

    extraction = await latest(sessionmaker, document_id)
    assert (extraction.invoice, extraction.checks, extraction.supplier_key) == (None, None, None)


# Duplicates --------------------------------------------------------------------------


async def test_a_second_copy_is_flagged_and_names_the_first(
    sessionmaker: Sessions, storage: MemoryStorage, user: TestUser
) -> None:
    first = await process(sessionmaker, storage, user, "first")
    second = await process(sessionmaker, storage, user, "second")

    assert outcomes(await latest(sessionmaker, first))["duplicate"] == "passed"
    assert reasons(await latest(sessionmaker, second), "duplicate") == [
        f"same supplier and invoice number 1612 as invoice.pdf ({first})"
    ]


async def test_the_duplicate_check_waits_for_a_concurrent_save_and_then_sees_it(
    sessionmaker: Sessions, storage: MemoryStorage, user: TestUser
) -> None:
    """Another transaction holds the supplier's lock while it saves a copy. The worker
    waits for it instead of checking too early, then finds the copy."""
    being_saved = await queue_document(sessionmaker, storage, user, title="other")
    checked = await queue_document(sessionmaker, storage, user, title="checked")
    async with sessionmaker() as session:  # the copy is not the worker's to process
        await session.execute(
            update(Job).where(Job.document_id == being_saved).values(status=JobStatus.DONE)
        )
        await session.commit()

    async with sessionmaker() as other:
        repo = DocumentRepository(other, user.tenant_id)
        await repo.lock_supplier(SUPPLIER_KEY)

        worker = make_worker(sessionmaker, storage, FakeProvider.from_texts([text()]))
        worker_run = asyncio.create_task(worker.run_once())
        await asyncio.sleep(0.5)
        assert not worker_run.done()  # waiting for the lock, not checking too early

        repo.add_extraction(saved_copy(user, being_saved))
        await other.commit()  # releases the lock

    assert await asyncio.wait_for(worker_run, 5) is True
    assert reasons(await latest(sessionmaker, checked), "duplicate") == [
        f"same supplier and invoice number 1612 as invoice.pdf ({being_saved})"
    ]


def saved_copy(user: TestUser, document_id: uuid.UUID) -> Extraction:
    """An extraction of the sample invoice, as another worker would store it."""
    return Extraction(
        tenant_id=user.tenant_id,
        document_id=document_id,
        invoice={"invoice_number": "1612", "total": "213.85"},
        model="fake-model",
        prompt_id="extraction-v1",
        attempts=1,
        input_tokens=0,
        output_tokens=0,
        latency_ms=0.0,
        supplier_key=SUPPLIER_KEY,
        invoice_number_key="1612",
        total=Decimal("213.85"),
        invoice_date=date(2026, 5, 24),
    )


async def test_two_copies_saved_at_the_same_time_give_exactly_one_flag(
    sessionmaker: Sessions, storage: MemoryStorage, user: TestUser
) -> None:
    copies = [await queue_document(sessionmaker, storage, user, title=t) for t in "ab"]
    providers = [GatedProvider() for _ in copies]
    runs = [
        asyncio.create_task(make_worker(sessionmaker, storage, provider).run_once())
        for provider in providers
    ]
    for provider in providers:
        await asyncio.wait_for(provider.started.wait(), 5)
    for provider in providers:  # both answers arrive together
        provider.release.set()
    await asyncio.wait_for(asyncio.gather(*runs), 5)

    flags = [outcomes(await latest(sessionmaker, d))["duplicate"] for d in copies]
    assert sorted(flags) == ["failed", "passed"]


# Tenants -----------------------------------------------------------------------------


async def test_another_tenants_vendor_master_and_invoices_are_never_used(
    sessionmaker: Sessions, storage: MemoryStorage, user: TestUser
) -> None:
    await process(sessionmaker, storage, user, "acme-copy")
    other = await new_user(sessionmaker, "b@example.com", tenant="other")

    document_id = await process(sessionmaker, storage, other, "other-copy")

    extraction = await latest(sessionmaker, document_id)
    assert outcomes(extraction)["duplicate"] == "passed"  # acme's copy is not seen
    assert reasons(extraction, "po_match") == ["PO PO-2026-07042 is not in the purchase orders"]
    # Unknown to this tenant's vendor master: duplicates are keyed by tax ID.
    assert extraction.supplier_key == "tax:DE218401107"


# The API -----------------------------------------------------------------------------


@pytest.fixture
def client(
    settings: Settings, sessionmaker: Sessions, storage: MemoryStorage
) -> Iterator[TestClient]:
    app = create_app(settings, probes=[], storage=storage)
    app.state.sessionmaker = sessionmaker
    with TestClient(app) as test_client:
        yield test_client


async def test_the_api_shows_checks_and_the_exports_name_failed_ones(
    sessionmaker: Sessions, storage: MemoryStorage, user: TestUser, client: TestClient
) -> None:
    document_id = await process(sessionmaker, storage, user, "wrong", total_amount=223.85)

    detail = client.get(f"/documents/{document_id}", headers=user.headers).json()
    assert detail["checks"]["version"] == "checks-v1"
    [arithmetic] = [r for r in detail["checks"]["results"] if r["name"] == "arithmetic"]
    assert arithmetic == {
        "name": "arithmetic",
        "outcome": "failed",
        "reasons": ["total 223.85 is not subtotal 199.86 + tax 13.99 = 213.85"],
    }

    [item] = client.get("/documents/export?format=json", headers=user.headers).json()
    assert item["failed_checks"] == ["arithmetic"]

    response = client.get("/documents/export?format=csv", headers=user.headers)
    [row] = list(csv.DictReader(io.StringIO(response.text)))
    assert row["failed_checks"] == "arithmetic"


async def test_a_document_without_an_extraction_has_null_checks(
    sessionmaker: Sessions, storage: MemoryStorage, user: TestUser, client: TestClient
) -> None:
    document_id = await queue_document(sessionmaker, storage, user)

    detail = client.get(f"/documents/{document_id}", headers=user.headers).json()
    [item] = client.get("/documents/export?format=json", headers=user.headers).json()

    assert (detail["checks"], item["failed_checks"]) == (None, None)
