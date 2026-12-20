"""The demo seed and "View demo", on a real Postgres with the real synthetic dataset."""

import shutil
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from evals.check_scoring import REFERENCE_DATES, check_invoices, dataset_vendor
from evals.loading import load_predictions, load_truths
from invoiceflow.api.app import create_app
from invoiceflow.auth.signin import set_password
from invoiceflow.checks import CheckContext, CheckSettings
from invoiceflow.db.models import (
    AuditEvent,
    Document,
    DocumentStatus,
    Extraction,
    Job,
    Role,
    Tenant,
    User,
)
from invoiceflow.demo.seed import (
    DEMO_TENANT,
    REFERENCE_DATE,
    SEED_APPROVAL,
    SEED_EMAIL,
    VISITOR_EMAIL,
    SeedError,
    SeedReport,
    seed_demo,
)
from invoiceflow.documents.review import approve_document
from invoiceflow.documents.upload import UploadLimits
from invoiceflow.settings import Settings
from invoiceflow.storage.base import tenant_documents_prefix
from invoiceflow.storage.memory import MemoryStorage
from invoiceflow.web.auth import COOKIE
from tests.integration.helpers import Sessions, new_user, queue_document

pytestmark = pytest.mark.anyio

ROOT = Path(__file__).resolve().parents[2]
DATASET = ROOT / "evals" / "dataset" / "v1"
RUN = ROOT / "evals" / "runs" / "v1-qwen3.5-9b.jsonl"
LIMITS = UploadLimits(max_bytes=5 * 1024 * 1024, max_pages=10, job_max_attempts=5)


@pytest.fixture
def small_dataset(tmp_path: Path) -> Path:
    """The first 12 invoices with the full vendor master: fast, and still has new
    suppliers, an auto-approved invoice and a failed check."""
    (tmp_path / "documents").mkdir()
    for pdf in sorted((DATASET / "documents").glob("*.pdf"))[:12]:
        shutil.copy(pdf, tmp_path / "documents" / pdf.name)
    for name in ("suppliers.json", "purchase_orders.json"):
        shutil.copy(DATASET / name, tmp_path / name)
    return tmp_path


async def seed(
    sessions: Sessions, storage: MemoryStorage, dataset: Path = DATASET, *, reset: bool = False
) -> SeedReport:
    return await seed_demo(
        sessions,
        storage,
        dataset_dir=dataset,
        run_file=RUN,
        limits=LIMITS,
        checks=CheckSettings(),
        reset=reset,
    )


async def demo_documents(sessions: Sessions) -> list[Document]:
    async with sessions() as session:
        tenant_id = await session.scalar(select(Tenant.id).where(Tenant.name == DEMO_TENANT))
        rows = await session.scalars(
            select(Document).where(Document.tenant_id == tenant_id).order_by(Document.created_at)
        )
        return list(rows)


async def latest_extractions(sessions: Sessions) -> dict[str, Extraction]:
    """The extraction of each demo document, by file name (inv-0001 ...)."""
    async with sessions() as session:
        rows = await session.execute(
            select(Document.original_filename, Extraction)
            .join(Extraction, Extraction.document_id == Document.id)
            .join(Tenant, Tenant.id == Document.tenant_id)
            .where(Tenant.name == DEMO_TENANT)
        )
        return {name.removesuffix(".pdf"): extraction for name, extraction in rows}


def test_the_seed_checks_as_on_the_reports_reference_date() -> None:
    assert REFERENCE_DATES["v1"] == REFERENCE_DATE


async def test_the_seed_loads_every_invoice_with_its_recorded_answer(
    sessionmaker: Sessions,
) -> None:
    storage = MemoryStorage()

    report = await seed(sessionmaker, storage)

    assert (report.loaded, report.deleted, report.skipped) == (150, 0, False)
    # Decision 7 of the M6 plan: the seed approves only clean first invoices.
    assert report.statuses == {"approved": 12, "auto_approved": 95, "needs_review": 43}

    # The stored answers and check results are the eval run's.
    truths = load_truths(DATASET)
    predictions = {p.doc_id: p for p in load_predictions(RUN, {t.doc_id for t in truths})}
    context = CheckContext(
        today=REFERENCE_DATES["v1"], settings=CheckSettings(), vendor=dataset_vendor(DATASET)
    )
    expected = check_invoices(truths, {d: p.invoice for d, p in predictions.items()}, context)
    stored = await latest_extractions(sessionmaker)
    assert stored.keys() == predictions.keys()
    for doc_id, extraction in stored.items():
        prediction = predictions[doc_id]
        assert extraction.model == "qwen3.5:9b"
        assert extraction.input_tokens == prediction.input_tokens
        assert prediction.invoice is not None
        assert extraction.invoice == prediction.invoice.model_dump(mode="json")
        # Same check outcomes; the reasons name an earlier document differently (the app
        # by file name and id, the eval by doc id).
        outcomes = [(r["name"], r["outcome"]) for r in extraction.checks["results"]]
        assert outcomes == [(r.name, r.outcome) for r in expected[doc_id].results], doc_id

    async with sessionmaker() as session:
        assert await session.scalar(select(func.count()).select_from(Job)) == 0
    assert len(await storage.list_objects("")) == 150


async def test_only_clean_first_invoices_are_approved_by_the_seed(
    sessionmaker: Sessions, small_dataset: Path
) -> None:
    await seed(sessionmaker, MemoryStorage(), small_dataset)

    async with sessionmaker() as session:
        seed_id = await session.scalar(select(User.id).where(User.email == SEED_EMAIL))
        approvals = list(
            await session.scalars(
                select(AuditEvent).where(AuditEvent.action == "approved").order_by(AuditEvent.id)
            )
        )
    stored = await latest_extractions(sessionmaker)
    approved_ids = {event.document_id for event in approvals}
    assert approvals
    for event in approvals:
        assert event.actor_id == seed_id
        assert event.details["comment"] == SEED_APPROVAL
        assert event.details["failed_checks"] == []
    for extraction in stored.values():
        codes = [reason["code"] for reason in extraction.routing["reasons"]]
        assert (extraction.document_id in approved_ids) == (codes == ["new_supplier"])


async def test_each_document_has_the_whole_audit_trail(
    sessionmaker: Sessions, small_dataset: Path
) -> None:
    await seed(sessionmaker, MemoryStorage(), small_dataset)
    document = (await demo_documents(sessionmaker))[0]

    async with sessionmaker() as session:
        events = list(
            await session.scalars(
                select(AuditEvent)
                .where(AuditEvent.document_id == document.id)
                .order_by(AuditEvent.id)
            )
        )
    assert [event.action for event in events][:3] == ["uploaded", "processing_started", "routed"]
    assert events[1].details == {"recorded_answer": RUN.name, "model": "qwen3.5:9b"}


async def test_a_second_seed_without_reset_changes_nothing(
    sessionmaker: Sessions, small_dataset: Path
) -> None:
    storage = MemoryStorage()
    await seed(sessionmaker, storage, small_dataset)
    before = [document.id for document in await demo_documents(sessionmaker)]

    report = await seed(sessionmaker, storage, small_dataset)

    assert report.skipped
    assert report.loaded == 0
    assert [document.id for document in await demo_documents(sessionmaker)] == before


async def test_reset_restores_the_seeded_state(sessionmaker: Sessions, small_dataset: Path) -> None:
    storage = MemoryStorage()
    first = await seed(sessionmaker, storage, small_dataset)
    documents = await demo_documents(sessionmaker)
    in_review = next(d for d in documents if d.status == DocumentStatus.NEEDS_REVIEW)
    async with sessionmaker() as session:
        seed_id = await session.scalar(select(User.id).where(User.email == SEED_EMAIL))
        assert seed_id is not None
        await approve_document(
            session, tenant_id=in_review.tenant_id, document_id=in_review.id, actor_id=seed_id
        )

    report = await seed(sessionmaker, storage, small_dataset, reset=True)

    assert report.deleted == 12
    assert report.statuses == first.statuses
    assert in_review.id not in {d.id for d in await demo_documents(sessionmaker)}
    prefix = tenant_documents_prefix(in_review.tenant_id)
    assert len(await storage.list_objects(prefix)) == 12


async def test_reset_leaves_other_tenants_alone(
    sessionmaker: Sessions, small_dataset: Path
) -> None:
    storage = MemoryStorage()
    other = await new_user(sessionmaker, "admin@acme.test")
    other_document = await queue_document(sessionmaker, storage, other)
    await seed(sessionmaker, storage, small_dataset)

    await seed(sessionmaker, storage, small_dataset, reset=True)

    async with sessionmaker() as session:
        assert await session.get(Document, other_document) is not None
    assert len(await storage.list_objects(tenant_documents_prefix(other.tenant_id))) == 1


async def test_a_visitor_email_in_another_tenant_stops_the_seed(
    sessionmaker: Sessions, small_dataset: Path
) -> None:
    await new_user(sessionmaker, VISITOR_EMAIL, Role.VIEWER, tenant="acme")

    with pytest.raises(SeedError, match="not as the demo tenant's viewer"):
        await seed(sessionmaker, MemoryStorage(), small_dataset)


async def test_a_dataset_without_recorded_answers_is_refused(
    sessionmaker: Sessions, small_dataset: Path
) -> None:
    (small_dataset / "documents" / "extra.pdf").write_bytes(b"%PDF-1.4")

    with pytest.raises(SeedError, match=r"no answer for extra\.pdf"):
        await seed(sessionmaker, MemoryStorage(), small_dataset)
    assert await demo_documents(sessionmaker) == []


# View demo --------------------------------------------------------------------------------


@pytest.fixture
def client(settings: Settings, sessionmaker: Sessions) -> Iterator[TestClient]:
    app = create_app(settings, probes=[], storage=MemoryStorage())
    app.state.sessionmaker = sessionmaker
    with TestClient(app, base_url="https://testserver", follow_redirects=False) as client:
        yield client


SAME_SITE = {"Origin": "https://testserver", "Accept": "text/html"}


async def test_view_demo_opens_a_read_only_session_on_the_demo(
    client: TestClient, sessionmaker: Sessions, small_dataset: Path
) -> None:
    await seed(sessionmaker, MemoryStorage(), small_dataset)

    response = client.post("/demo", headers=SAME_SITE)

    assert response.status_code == 303
    assert response.headers["location"] == "/app/documents"
    assert "HttpOnly" in response.headers["set-cookie"]
    page = client.get("/app/documents", headers=SAME_SITE)
    assert page.status_code == 200
    assert "Synthetic invoices" in page.text
    assert "nothing can be changed" in page.text
    assert "Demo visitor" in page.text
    assert VISITOR_EMAIL not in page.text
    assert 'href="/app/upload"' not in page.text
    async with sessionmaker() as session:
        visitor = await session.scalar(select(User).where(User.email == VISITOR_EMAIL))
    assert visitor is not None
    assert visitor.role == Role.VIEWER
    assert visitor.password_hash is None


async def test_view_demo_from_another_site_is_refused(
    client: TestClient, sessionmaker: Sessions, small_dataset: Path
) -> None:
    await seed(sessionmaker, MemoryStorage(), small_dataset)

    response = client.post("/demo", headers={"Origin": "https://evil.example"})

    assert response.status_code == 403
    assert COOKIE not in client.cookies


async def test_view_demo_before_the_seed_says_so(client: TestClient) -> None:
    response = client.post("/demo", headers=SAME_SITE)

    assert response.status_code == 503
    assert "invoiceflow seed-demo" in response.text


async def test_the_visitor_cannot_sign_in_with_a_password(
    client: TestClient, sessionmaker: Sessions, small_dataset: Path
) -> None:
    await seed(sessionmaker, MemoryStorage(), small_dataset)

    response = client.post(
        "/login", data={"email": VISITOR_EMAIL, "password": "x" * 20}, headers=SAME_SITE
    )

    assert response.status_code == 401


async def test_other_tenants_see_no_demo_banner(client: TestClient, sessionmaker: Sessions) -> None:
    await new_user(sessionmaker, "admin@acme.test")
    async with sessionmaker() as session:
        await set_password(session, "admin@acme.test", "a long enough password")
        await session.commit()
    client.post(
        "/login",
        data={"email": "admin@acme.test", "password": "a long enough password"},
        headers=SAME_SITE,
    )

    page = client.get("/app/documents", headers=SAME_SITE)

    assert page.status_code == 200
    assert "Synthetic invoices" not in page.text
