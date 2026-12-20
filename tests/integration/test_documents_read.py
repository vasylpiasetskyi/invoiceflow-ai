"""GET /documents, /documents/{id}, /documents/{id}/file and /documents/export.

Documents are inserted directly with chosen upload times, so ordering and pagination
can be checked exactly. Storage is in memory.
"""

import csv
import io
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient

from invoiceflow.api.app import create_app
from invoiceflow.db.models import Document, DocumentStatus, Extraction, Job, JobKind, Role
from invoiceflow.extraction.schema import Invoice, LineItem
from invoiceflow.settings import Settings
from invoiceflow.storage.base import new_document_key
from invoiceflow.storage.memory import MemoryStorage
from tests.integration.helpers import Sessions, TestUser, new_user
from tests.pdfs import make_pdf

T0 = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)
EXPORT_MAX = 5


@pytest.fixture
def client(settings: Settings, sessionmaker: Sessions) -> Iterator[TestClient]:
    settings = settings.model_copy(update={"export_max_documents": EXPORT_MAX})
    app = create_app(settings, probes=[], storage=MemoryStorage())
    app.state.sessionmaker = sessionmaker
    with TestClient(app) as test_client:
        yield test_client


async def add_document(
    sessions: Sessions,
    owner: TestUser,
    *,
    at: datetime = T0,
    status: DocumentStatus = DocumentStatus.QUEUED,
    filename: str = "inv.pdf",
    doc_id: uuid.UUID | None = None,
) -> Document:
    document = Document(
        id=doc_id or uuid.uuid4(),
        tenant_id=owner.tenant_id,
        status=status,
        file_sha256=uuid.uuid4().hex * 2,
        storage_key=new_document_key(owner.tenant_id),
        original_filename=filename,
        size_bytes=100,
        pages=1,
        uploaded_by=owner.user_id,
        created_at=at,
        updated_at=at,
    )
    async with sessions() as session:
        session.add(document)
        await session.flush()
        session.add(
            Job(
                tenant_id=owner.tenant_id,
                document_id=document.id,
                kind=JobKind.EXTRACT,
                max_attempts=5,
            )
        )
        await session.commit()
    return document


async def add_extraction(
    sessions: Sessions,
    document: Document,
    invoice: Invoice | None,
    *,
    at: datetime,
    error: str | None = None,
) -> None:
    async with sessions() as session:
        session.add(
            Extraction(
                tenant_id=document.tenant_id,
                document_id=document.id,
                invoice=invoice.model_dump(mode="json") if invoice else None,
                error=error,
                problems=[],
                model="qwen3.5:9b",
                prompt_id="extraction/v1",
                attempts=1,
                input_tokens=1200,
                output_tokens=300,
                cost_usd=Decimal("0"),
                latency_ms=6400.0,
                created_at=at,
            )
        )
        await session.commit()


def ids(response_items: list[dict[str, object]]) -> list[str]:
    return [str(item["id"]) for item in response_items]


# Detail ------------------------------------------------------------------------------------


@pytest.mark.anyio
async def test_detail_of_a_new_upload_shows_the_queued_job(
    client: TestClient, sessionmaker: Sessions
) -> None:
    admin = await new_user(sessionmaker, "admin@acme.test")
    upload = client.post(
        "/documents", headers=admin.headers, files={"file": ("a.pdf", make_pdf(), "x")}
    )

    response = client.get(f"/documents/{upload.json()['id']}", headers=admin.headers)

    assert response.status_code == 200
    body = response.json()
    assert (body["status"], body["original_filename"]) == ("queued", "a.pdf")
    assert body["extraction"] is None
    assert body["checks"] is None
    job = body["job"]
    assert (job["status"], job["attempts"], job["max_attempts"], job["last_error"]) == (
        "queued",
        0,
        5,
        None,
    )


@pytest.mark.anyio
async def test_detail_shows_the_latest_extraction(
    client: TestClient, sessionmaker: Sessions
) -> None:
    admin = await new_user(sessionmaker, "admin@acme.test")
    document = await add_document(sessionmaker, admin, status=DocumentStatus.NEEDS_REVIEW)
    await add_extraction(sessionmaker, document, None, at=T0, error="LLM timed out")
    invoice = Invoice(
        supplier_name="Nordwind Supplies",
        invoice_number="INV-7",
        total=Decimal("119.00"),
        line_items=[LineItem(description="Work", quantity=Decimal(1), amount=Decimal(100))],
    )
    await add_extraction(sessionmaker, document, invoice, at=T0 + timedelta(minutes=1))

    body = client.get(f"/documents/{document.id}", headers=admin.headers).json()

    extraction = body["extraction"]
    assert extraction["error"] is None
    assert extraction["invoice"]["invoice_number"] == "INV-7"
    assert Decimal(extraction["invoice"]["total"]) == Decimal("119.00")
    assert extraction["invoice"]["line_items"][0]["description"] == "Work"
    assert (extraction["model"], extraction["prompt_id"]) == ("qwen3.5:9b", "extraction/v1")


@pytest.mark.anyio
async def test_an_unknown_id_is_404_and_a_bad_id_is_422(
    client: TestClient, sessionmaker: Sessions
) -> None:
    admin = await new_user(sessionmaker, "admin@acme.test")

    missing = client.get(f"/documents/{uuid.uuid4()}", headers=admin.headers)
    bad = client.get("/documents/not-a-uuid", headers=admin.headers)

    assert missing.status_code == 404
    assert missing.json() == {"detail": "document not found"}
    assert bad.status_code == 422


# List and pagination -----------------------------------------------------------------------


@pytest.mark.anyio
async def test_the_list_is_newest_first_and_a_viewer_can_read_it(
    client: TestClient, sessionmaker: Sessions
) -> None:
    admin = await new_user(sessionmaker, "admin@acme.test")
    viewer = await new_user(sessionmaker, "viewer@acme.test", Role.VIEWER)
    old = await add_document(sessionmaker, admin, at=T0)
    new = await add_document(sessionmaker, admin, at=T0 + timedelta(hours=1))

    response = client.get("/documents", headers=viewer.headers)

    assert response.status_code == 200
    assert ids(response.json()["items"]) == [str(new.id), str(old.id)]
    assert response.json()["next_cursor"] is None


@pytest.mark.anyio
async def test_the_list_filters_by_status_and_upload_time(
    client: TestClient, sessionmaker: Sessions
) -> None:
    admin = await new_user(sessionmaker, "admin@acme.test")
    early = await add_document(sessionmaker, admin, at=T0, status=DocumentStatus.FAILED)
    middle = await add_document(sessionmaker, admin, at=T0 + timedelta(hours=1))
    late = await add_document(sessionmaker, admin, at=T0 + timedelta(hours=2))

    def listed(**params: str) -> list[str]:
        response = client.get("/documents", headers=admin.headers, params=params)
        assert response.status_code == 200, response.text
        return ids(response.json()["items"])

    assert listed(status="failed") == [str(early.id)]
    assert listed(status="queued") == [str(late.id), str(middle.id)]
    window = {
        "created_from": (T0 + timedelta(hours=1)).isoformat(),
        "created_to": (T0 + timedelta(hours=2)).isoformat(),  # exclusive
    }
    assert listed(**window) == [str(middle.id)]


@pytest.mark.anyio
@pytest.mark.parametrize(
    "params",
    [
        {"status": "done"},
        {"created_from": "2026-12-01T09:00:00"},  # no timezone
        {"limit": "0"},
        {"limit": "101"},
        {"cursor": "garbage"},
    ],
)
async def test_bad_list_parameters_are_422(
    client: TestClient, sessionmaker: Sessions, params: dict[str, str]
) -> None:
    admin = await new_user(sessionmaker, "admin@acme.test")

    response = client.get("/documents", headers=admin.headers, params=params)

    assert response.status_code == 422


@pytest.mark.anyio
async def test_pages_stay_correct_while_new_documents_arrive(
    client: TestClient, sessionmaker: Sessions
) -> None:
    admin = await new_user(sessionmaker, "admin@acme.test")
    docs = [await add_document(sessionmaker, admin, at=T0 + timedelta(minutes=i)) for i in range(5)]
    newest_first = [str(doc.id) for doc in reversed(docs)]

    first = client.get("/documents", headers=admin.headers, params={"limit": 2}).json()
    # Two uploads land between the requests; with offsets they would shift the pages.
    for minutes in (10, 11):
        await add_document(sessionmaker, admin, at=T0 + timedelta(minutes=minutes))
    second = client.get(
        "/documents", headers=admin.headers, params={"limit": 2, "cursor": first["next_cursor"]}
    ).json()
    third = client.get(
        "/documents", headers=admin.headers, params={"limit": 2, "cursor": second["next_cursor"]}
    ).json()

    assert ids(first["items"]) == newest_first[0:2]
    assert ids(second["items"]) == newest_first[2:4]
    assert ids(third["items"]) == newest_first[4:5]
    assert third["next_cursor"] is None


@pytest.mark.anyio
async def test_documents_with_the_same_upload_time_are_each_listed_once(
    client: TestClient, sessionmaker: Sessions
) -> None:
    admin = await new_user(sessionmaker, "admin@acme.test")
    same_time = [await add_document(sessionmaker, admin, at=T0) for _ in range(3)]

    seen: list[str] = []
    cursor = None
    for _ in range(5):
        params: dict[str, str | int] = {"limit": 1}
        if cursor:
            params["cursor"] = cursor
        page = client.get("/documents", headers=admin.headers, params=params).json()
        seen += ids(page["items"])
        cursor = page["next_cursor"]
        if cursor is None:
            break

    assert sorted(seen) == sorted(str(doc.id) for doc in same_time)


# Download link -----------------------------------------------------------------------------


@pytest.mark.anyio
async def test_the_file_endpoint_returns_a_short_lived_link(
    client: TestClient, sessionmaker: Sessions
) -> None:
    viewer = await new_user(sessionmaker, "viewer@acme.test", Role.VIEWER)
    document = await add_document(sessionmaker, viewer)

    response = client.get(f"/documents/{document.id}/file", headers=viewer.headers)

    assert response.status_code == 200
    assert response.json()["expires_in"] == 300
    assert document.storage_key in response.json()["url"]


# Export ------------------------------------------------------------------------------------


@pytest.mark.anyio
async def test_export_as_json_includes_the_invoice_and_line_items(
    client: TestClient, sessionmaker: Sessions
) -> None:
    admin = await new_user(sessionmaker, "admin@acme.test")
    done = await add_document(sessionmaker, admin, at=T0, status=DocumentStatus.APPROVED)
    invoice = Invoice(invoice_number="INV-1", line_items=[LineItem(description="A")])
    await add_extraction(sessionmaker, done, invoice, at=T0)
    waiting = await add_document(sessionmaker, admin, at=T0 + timedelta(minutes=1))

    response = client.get("/documents/export", headers=admin.headers)

    assert response.status_code == 200
    assert response.headers["content-disposition"] == 'attachment; filename="documents.json"'
    items = response.json()
    assert ids(items) == [str(waiting.id), str(done.id)]
    assert items[0]["invoice"] is None
    assert items[1]["invoice"]["invoice_number"] == "INV-1"
    assert items[1]["invoice"]["line_items"] == [
        {"description": "A", "quantity": None, "unit_price": None, "amount": None}
    ]


@pytest.mark.anyio
async def test_export_as_csv_neutralises_formulas(
    client: TestClient, sessionmaker: Sessions
) -> None:
    admin = await new_user(sessionmaker, "admin@acme.test")
    document = await add_document(sessionmaker, admin, filename="=1+1.pdf")
    invoice = Invoice(supplier_name='=HYPERLINK("http://x","pay")', total=Decimal("-5.00"))
    await add_extraction(sessionmaker, document, invoice, at=T0)

    response = client.get("/documents/export", headers=admin.headers, params={"format": "csv"})

    assert response.status_code == 200
    assert response.headers["content-type"] == "text/csv; charset=utf-8"
    [row] = list(csv.DictReader(io.StringIO(response.text)))
    assert row["original_filename"] == "'=1+1.pdf"
    assert row["supplier_name"] == '\'=HYPERLINK("http://x","pay")'
    assert row["total"] == "-5.00"


@pytest.mark.anyio
async def test_export_takes_the_list_filters_and_refuses_too_many(
    client: TestClient, sessionmaker: Sessions
) -> None:
    admin = await new_user(sessionmaker, "admin@acme.test")
    failed = await add_document(sessionmaker, admin, status=DocumentStatus.FAILED)
    for i in range(EXPORT_MAX):
        await add_document(sessionmaker, admin, at=T0 + timedelta(minutes=i + 1))

    only_failed = client.get(
        "/documents/export", headers=admin.headers, params={"status": "failed"}
    )
    everything = client.get("/documents/export", headers=admin.headers)

    assert ids(only_failed.json()) == [str(failed.id)]
    assert everything.status_code == 422
    assert "narrow the filters" in everything.json()["detail"]


# Tenant isolation --------------------------------------------------------------------------


@pytest.mark.anyio
async def test_another_tenants_document_is_invisible_everywhere(
    client: TestClient, sessionmaker: Sessions
) -> None:
    acme = await new_user(sessionmaker, "admin@acme.test")
    globex = await new_user(sessionmaker, "admin@globex.test", tenant="globex")
    secret = await add_document(sessionmaker, acme)
    await add_extraction(sessionmaker, secret, Invoice(invoice_number="ACME-1"), at=T0)
    own = await add_document(sessionmaker, globex)

    listed = client.get("/documents", headers=globex.headers).json()
    by_id = client.get(f"/documents/{secret.id}", headers=globex.headers)
    download = client.get(f"/documents/{secret.id}/file", headers=globex.headers)
    exported = client.get("/documents/export", headers=globex.headers).json()
    exported_csv = client.get(
        "/documents/export", headers=globex.headers, params={"format": "csv"}
    ).text

    assert ids(listed["items"]) == [str(own.id)]
    assert by_id.status_code == 404
    assert download.status_code == 404
    assert ids(exported) == [str(own.id)]
    assert str(secret.id) not in exported_csv
    assert "ACME-1" not in exported_csv
    # The owner still sees it.
    assert client.get(f"/documents/{secret.id}", headers=acme.headers).status_code == 200


@pytest.mark.anyio
@pytest.mark.parametrize(
    "path", ["/documents", "/documents/export", f"/documents/{uuid.UUID(int=1)}"]
)
async def test_reads_need_a_key(client: TestClient, path: str) -> None:
    assert client.get(path).status_code == 401
