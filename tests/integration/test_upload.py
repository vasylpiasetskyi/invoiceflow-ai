"""POST /documents and the upload service, against a real Postgres.

Storage is in memory here; the S3 implementation has its own tests against MinIO.
"""

import asyncio
from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from invoiceflow.api.app import create_app
from invoiceflow.auth.keys import NewKey
from invoiceflow.auth.users import authenticate, create_user
from invoiceflow.db.models import Document, Job, JobKind, JobStatus, Role
from invoiceflow.documents.upload import UploadLimits, upload_document
from invoiceflow.settings import Settings
from invoiceflow.storage.base import StorageError, tenant_documents_prefix
from invoiceflow.storage.memory import MemoryStorage
from tests.pdfs import make_pdf

Sessions = async_sessionmaker[AsyncSession]

MAX_BYTES = 20_000
MAX_PAGES = 3
LIMITS = UploadLimits(max_bytes=MAX_BYTES, max_pages=MAX_PAGES, job_max_attempts=4)


async def new_user(
    sessions: Sessions, email: str, role: Role = Role.ADMIN, tenant: str = "acme"
) -> NewKey:
    async with sessions() as session:
        _, key = await create_user(session, email=email, role=role, tenant_name=tenant)
        await session.commit()
    return key


def bearer(key: NewKey) -> dict[str, str]:
    return {"Authorization": f"Bearer {key.key}"}


def pdf_form(data: bytes, filename: str = "invoice.pdf") -> dict[str, tuple[str, bytes, str]]:
    return {"file": (filename, data, "application/pdf")}


async def count(sessions: Sessions, model: type[Document] | type[Job]) -> int:
    async with sessions() as session:
        return await session.scalar(select(func.count()).select_from(model)) or 0


class BrokenStorage(MemoryStorage):
    async def put(self, key: str, data: bytes, *, content_type: str) -> None:
        raise StorageError("storage request failed (ServiceUnavailable)")


@pytest.fixture
def storage() -> MemoryStorage:
    return MemoryStorage()


@pytest.fixture
def client(
    settings: Settings, sessionmaker: Sessions, storage: MemoryStorage
) -> Iterator[TestClient]:
    settings = settings.model_copy(
        update={"max_upload_bytes": MAX_BYTES, "max_upload_pages": MAX_PAGES, "job_max_attempts": 4}
    )
    app = create_app(settings, probes=[], storage=storage)
    app.state.sessionmaker = sessionmaker
    with TestClient(app) as test_client:
        yield test_client


# API: success and idempotency ---------------------------------------------------------


@pytest.mark.anyio
async def test_upload_stores_the_file_and_queues_one_job(
    client: TestClient, sessionmaker: Sessions, storage: MemoryStorage
) -> None:
    key = await new_user(sessionmaker, "admin@acme.test")
    data = make_pdf(2)

    response = client.post("/documents", headers=bearer(key), files=pdf_form(data))

    assert response.status_code == 201
    body = response.json()
    assert response.headers["Location"] == f"/documents/{body['id']}"
    assert (body["status"], body["original_filename"], body["pages"]) == (
        "queued",
        "invoice.pdf",
        2,
    )
    assert body["size_bytes"] == len(data)

    async with sessionmaker() as session:
        principal = await authenticate(session, key.key)
        assert principal is not None
        document = await session.scalar(select(Document))
        job = await session.scalar(select(Job))
    assert document is not None
    assert job is not None
    assert document.tenant_id == principal.tenant_id
    assert document.uploaded_by == principal.user_id
    assert document.storage_key.startswith(tenant_documents_prefix(principal.tenant_id))
    assert "invoice" not in document.storage_key  # never the user's file name
    assert (job.document_id, job.kind, job.status, job.attempts, job.max_attempts) == (
        document.id,
        JobKind.EXTRACT,
        JobStatus.QUEUED,
        0,
        4,
    )
    assert await storage.get(document.storage_key) == data
    assert storage.content_type(document.storage_key) == "application/pdf"


@pytest.mark.anyio
async def test_uploading_the_same_file_again_returns_the_existing_document(
    client: TestClient, sessionmaker: Sessions, storage: MemoryStorage
) -> None:
    key = await new_user(sessionmaker, "admin@acme.test")
    data = make_pdf()

    first = client.post("/documents", headers=bearer(key), files=pdf_form(data, "a.pdf"))
    again = client.post("/documents", headers=bearer(key), files=pdf_form(data, "b.pdf"))

    assert (first.status_code, again.status_code) == (201, 200)
    assert again.json()["id"] == first.json()["id"]
    assert again.json()["original_filename"] == "a.pdf"
    assert "Location" not in again.headers
    assert await count(sessionmaker, Document) == 1
    assert await count(sessionmaker, Job) == 1
    assert len(await storage.list_objects("")) == 1


@pytest.mark.anyio
async def test_two_tenants_can_upload_the_same_file(
    client: TestClient, sessionmaker: Sessions, storage: MemoryStorage
) -> None:
    acme = await new_user(sessionmaker, "admin@acme.test")
    globex = await new_user(sessionmaker, "admin@globex.test", tenant="globex")
    data = make_pdf()

    first = client.post("/documents", headers=bearer(acme), files=pdf_form(data))
    second = client.post("/documents", headers=bearer(globex), files=pdf_form(data))

    assert (first.status_code, second.status_code) == (201, 201)
    assert first.json()["id"] != second.json()["id"]
    assert len(await storage.list_objects("")) == 2


@pytest.mark.anyio
async def test_a_path_in_the_file_name_is_dropped(
    client: TestClient, sessionmaker: Sessions
) -> None:
    key = await new_user(sessionmaker, "admin@acme.test")

    response = client.post(
        "/documents", headers=bearer(key), files=pdf_form(make_pdf(), "../../etc/inv.pdf")
    )

    assert response.json()["original_filename"] == "inv.pdf"


# API: who may upload ---------------------------------------------------------------------


@pytest.mark.anyio
async def test_a_viewer_cannot_upload(
    client: TestClient, sessionmaker: Sessions, storage: MemoryStorage
) -> None:
    key = await new_user(sessionmaker, "viewer@acme.test", Role.VIEWER)

    response = client.post("/documents", headers=bearer(key), files=pdf_form(make_pdf()))

    assert response.status_code == 403
    assert await count(sessionmaker, Document) == 0
    assert await storage.list_objects("") == []


@pytest.mark.anyio
async def test_an_upload_without_a_key_is_401(client: TestClient) -> None:
    response = client.post("/documents", files=pdf_form(make_pdf()))

    assert response.status_code == 401


# API: guards -------------------------------------------------------------------------------


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("data", "status_code"),
    [
        (b"PK\x03\x04 a zip file", 415),
        (b"", 422),
        (b"%PDF-1.7\nnot really a pdf", 422),
        (make_pdf(1, encrypted=True), 422),
        (make_pdf(MAX_PAGES + 1), 422),
        # Over the limit, but within the multipart allowance: caught while reading.
        (b"%PDF-" + b"0" * MAX_BYTES, 413),
        # Far over the limit: refused from the Content-Length header.
        (b"%PDF-" + b"0" * (MAX_BYTES + 100_000), 413),
    ],
    ids=["zip", "empty", "garbage", "encrypted", "too-many-pages", "too-large", "far-too-large"],
)
async def test_files_that_break_a_guard_are_refused_and_not_stored(
    client: TestClient,
    sessionmaker: Sessions,
    storage: MemoryStorage,
    data: bytes,
    status_code: int,
) -> None:
    key = await new_user(sessionmaker, "admin@acme.test")

    response = client.post("/documents", headers=bearer(key), files=pdf_form(data))

    assert response.status_code == status_code
    assert response.json()["detail"]
    assert await count(sessionmaker, Document) == 0
    assert await storage.list_objects("") == []


@pytest.mark.anyio
async def test_a_request_without_a_file_field_is_422(
    client: TestClient, sessionmaker: Sessions
) -> None:
    key = await new_user(sessionmaker, "admin@acme.test")

    wrong_field = client.post(
        "/documents", headers=bearer(key), files={"upload": ("a.pdf", make_pdf(), "x")}
    )
    json_body = client.post("/documents", headers=bearer(key), json={"file": "a.pdf"})

    assert wrong_field.status_code == 422
    assert json_body.status_code == 422


@pytest.mark.anyio
async def test_a_body_without_content_length_is_411(
    client: TestClient, sessionmaker: Sessions
) -> None:
    key = await new_user(sessionmaker, "admin@acme.test")

    # A generator body is sent with chunked transfer encoding, without Content-Length.
    response = client.post(
        "/documents",
        headers={**bearer(key), "Content-Type": "multipart/form-data; boundary=x"},
        content=iter([b"--x--\r\n"]),
    )

    assert response.status_code == 411


@pytest.mark.anyio
async def test_storage_down_is_503_and_leaves_no_row(
    settings: Settings, sessionmaker: Sessions
) -> None:
    key = await new_user(sessionmaker, "admin@acme.test")
    app = create_app(settings, probes=[], storage=BrokenStorage())
    app.state.sessionmaker = sessionmaker

    with TestClient(app) as client:
        response = client.post("/documents", headers=bearer(key), files=pdf_form(make_pdf()))

    assert response.status_code == 503
    assert response.json() == {"detail": "storage is unavailable; try again later"}
    assert await count(sessionmaker, Document) == 0


# Service: failures and races ---------------------------------------------------------


@pytest.mark.anyio
async def test_a_failed_transaction_deletes_the_stored_file(sessionmaker: Sessions) -> None:
    key = await new_user(sessionmaker, "admin@acme.test")
    async with sessionmaker() as session:
        principal = await authenticate(session, key.key)
    assert principal is not None
    storage = MemoryStorage()
    # max_attempts=0 breaks a check constraint on jobs, after the file is stored.
    bad_limits = UploadLimits(max_bytes=MAX_BYTES, max_pages=MAX_PAGES, job_max_attempts=0)

    async with sessionmaker() as session:
        with pytest.raises(IntegrityError):
            await upload_document(
                session,
                storage,
                tenant_id=principal.tenant_id,
                user_id=principal.user_id,
                data=make_pdf(),
                filename="a.pdf",
                limits=bad_limits,
            )

    assert await storage.list_objects("") == []
    assert await count(sessionmaker, Document) == 0


class GatedStorage(MemoryStorage):
    """Holds every put until `expected` puts have arrived, so uploads overlap."""

    def __init__(self, expected: int) -> None:
        super().__init__()
        self._expected = expected
        self._arrived = 0
        self._all_in = asyncio.Event()

    async def put(self, key: str, data: bytes, *, content_type: str) -> None:
        await super().put(key, data, content_type=content_type)
        self._arrived += 1
        if self._arrived >= self._expected:
            self._all_in.set()
        await asyncio.wait_for(self._all_in.wait(), timeout=10)


@pytest.mark.anyio
async def test_concurrent_uploads_of_one_file_make_one_document(sessionmaker: Sessions) -> None:
    key = await new_user(sessionmaker, "admin@acme.test")
    async with sessionmaker() as session:
        principal = await authenticate(session, key.key)
    assert principal is not None
    storage = GatedStorage(expected=2)
    data = make_pdf()

    async def one_upload() -> tuple[object, bool]:
        async with sessionmaker() as session:
            result = await upload_document(
                session,
                storage,
                tenant_id=principal.tenant_id,
                user_id=principal.user_id,
                data=data,
                filename="a.pdf",
                limits=LIMITS,
            )
        return result.document.id, result.created

    results = await asyncio.gather(one_upload(), one_upload())

    assert {doc_id for doc_id, _ in results} == {results[0][0]}
    assert sorted(created for _, created in results) == [False, True]
    assert await count(sessionmaker, Document) == 1
    assert await count(sessionmaker, Job) == 1
    # Both uploads stored the file; the loser deleted its copy.
    assert len(await storage.list_objects("")) == 1
