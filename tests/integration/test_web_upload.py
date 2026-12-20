"""The upload page: several files at once, a result per file, admins only."""

import re
from collections.abc import Iterator
from html import unescape

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from invoiceflow.api.app import create_app
from invoiceflow.db.models import Document, Job, Role
from invoiceflow.settings import Settings
from invoiceflow.storage.memory import MemoryStorage
from invoiceflow.web.upload import MAX_FILES
from tests.integration.helpers import Sessions, TestUser, new_user
from tests.integration.test_web_auth import BASE, PAGE, csrf_of, sign_in, with_password
from tests.pdfs import make_pdf, make_text_pdf

pytestmark = pytest.mark.anyio

MAX_BYTES = 4000  # small, so a test can send a file over it cheaply
ROW_ID = re.compile(r'<tr id="doc-([0-9a-f-]{36})"')


def pdf(number: str) -> bytes:
    return make_text_pdf(["INVOICE", f"Invoice number: {number}"])


@pytest.fixture
def storage() -> MemoryStorage:
    return MemoryStorage()


@pytest.fixture
def client(
    settings: Settings, sessionmaker: Sessions, storage: MemoryStorage
) -> Iterator[TestClient]:
    settings = settings.model_copy(update={"max_upload_bytes": MAX_BYTES})
    app = create_app(settings, probes=[], storage=storage)
    app.state.sessionmaker = sessionmaker
    with TestClient(app, base_url=BASE, follow_redirects=False) as test_client:
        yield test_client


@pytest.fixture
async def admin(sessionmaker: Sessions) -> TestUser:
    user = await new_user(sessionmaker, "admin@acme.test")
    return await with_password(sessionmaker, user, "admin@acme.test")


@pytest.fixture
def signed_in(client: TestClient, admin: TestUser) -> TestClient:
    assert sign_in(client, "admin@acme.test").status_code == 303
    return client


def upload(
    client: TestClient, files: list[tuple[str, bytes]], *, htmx: bool = False
) -> tuple[int, str]:
    headers = {"HX-Request": "true"} if htmx else PAGE
    response = client.post(
        "/app/upload",
        data={"csrf_token": csrf_of(client)},
        files=[("files", (name, data, "application/pdf")) for name, data in files],
        headers=headers,
    )
    return response.status_code, unescape(response.text)


async def count(sessions: Sessions, model: type[Document] | type[Job]) -> int:
    async with sessions() as session:
        return await session.scalar(select(func.count()).select_from(model)) or 0


async def test_an_admin_uploads_two_files_and_gets_two_queued_documents(
    signed_in: TestClient, sessionmaker: Sessions
) -> None:
    code, text = upload(signed_in, [("a.pdf", pdf("1")), ("b.pdf", pdf("2"))])

    assert code == 200
    assert re.search(r"Uploaded <span[^>]*>2</span>", text)
    assert "a.pdf" in text
    assert "b.pdf" in text
    assert len(ROW_ID.findall(text)) == 2
    assert text.count('hx-trigger="every') == 2  # each row follows its status
    assert await count(sessionmaker, Document) == 2
    assert await count(sessionmaker, Job) == 2


async def test_a_file_uploaded_again_shows_the_existing_document(
    signed_in: TestClient, sessionmaker: Sessions
) -> None:
    data = pdf("1")
    _, first = upload(signed_in, [("a.pdf", data)])
    [first_id] = ROW_ID.findall(first)

    code, again = upload(signed_in, [("copy-of-a.pdf", data)])

    assert code == 200
    assert "Already uploaded" in again
    assert ROW_ID.findall(again) == [first_id]
    assert f'href="/app/documents/{first_id}"' in again
    assert "Uploaded <span" not in again
    assert await count(sessionmaker, Document) == 1
    assert await count(sessionmaker, Job) == 1


async def test_a_non_pdf_and_a_large_file_are_refused_with_the_reason(
    signed_in: TestClient, sessionmaker: Sessions, storage: MemoryStorage
) -> None:
    too_large = pdf("1") + b"%" * MAX_BYTES

    code, text = upload(
        signed_in,
        [("notes.txt", b"just text"), ("big.pdf", too_large), ("ok.pdf", pdf("2"))],
    )

    assert code == 200
    assert re.search(r"notes\.txt</span>\s*<span[^>]*>The file is not a PDF\.<", text)
    assert re.search(
        r"big\.pdf</span>\s*<span[^>]*>It is larger than [\d.]+ MB, the limit\.<", text
    )
    assert len(ROW_ID.findall(text)) == 1  # the good file still went in
    assert await count(sessionmaker, Document) == 1
    assert len(await storage.list_objects("")) == 1


async def test_an_unreadable_pdf_is_refused_with_the_reason(signed_in: TestClient) -> None:
    _, text = upload(signed_in, [("locked.pdf", make_pdf(encrypted=True))])

    assert "The PDF is encrypted." in text


async def test_too_many_files_upload_none(signed_in: TestClient, sessionmaker: Sessions) -> None:
    files = [(f"{n}.pdf", pdf(str(n))) for n in range(MAX_FILES + 1)]

    code, text = upload(signed_in, files)

    assert code == 200
    assert f"Upload at most {MAX_FILES} files at a time." in text
    assert await count(sessionmaker, Document) == 0


async def test_a_body_over_the_limit_is_refused_before_it_is_read(
    signed_in: TestClient, sessionmaker: Sessions
) -> None:
    csrf = csrf_of(signed_in)
    huge = b"%" * (MAX_FILES * (MAX_BYTES + 64 * 1024) + 1)

    response = signed_in.post(
        "/app/upload",
        data={"csrf_token": csrf},
        files=[("files", ("huge.pdf", huge, "application/pdf"))],
        headers=PAGE,
    )

    assert response.status_code == 413
    assert "too large together" in response.text
    assert await count(sessionmaker, Document) == 0


async def test_htmx_gets_only_the_outcome(signed_in: TestClient) -> None:
    code, text = upload(signed_in, [("a.pdf", pdf("1"))], htmx=True)

    assert code == 200
    assert "<html" not in text
    assert "a.pdf" in text


async def test_no_file_chosen_says_so(signed_in: TestClient) -> None:
    response = signed_in.post(
        "/app/upload",
        data={"csrf_token": csrf_of(signed_in)},
        files=[("files", ("", b"", "application/octet-stream"))],
        headers=PAGE,
    )

    assert response.status_code == 200
    assert "Choose at least one PDF." in response.text


async def test_the_upload_needs_the_csrf_token(
    signed_in: TestClient, sessionmaker: Sessions
) -> None:
    response = signed_in.post(
        "/app/upload",
        files=[("files", ("a.pdf", pdf("1"), "application/pdf"))],
        headers=PAGE,
    )

    assert response.status_code == 403
    assert await count(sessionmaker, Document) == 0


async def test_a_viewer_gets_403(
    client: TestClient, admin: TestUser, sessionmaker: Sessions
) -> None:
    viewer = await new_user(sessionmaker, "viewer@acme.test", Role.VIEWER)
    await with_password(sessionmaker, viewer, "viewer@acme.test")
    sign_in(client, "viewer@acme.test")

    page = client.get("/app/upload", headers=PAGE)
    posted = client.post(
        "/app/upload",
        data={"csrf_token": csrf_of(client)},
        files=[("files", ("a.pdf", pdf("1"), "application/pdf"))],
        headers=PAGE,
    )

    assert page.status_code == 403
    assert posted.status_code == 403
    assert await count(sessionmaker, Document) == 0
    assert 'href="/app/upload"' not in client.get("/app/documents", headers=PAGE).text


async def test_the_page_states_the_limits(signed_in: TestClient) -> None:
    text = signed_in.get("/app/upload", headers=PAGE).text

    assert f"at most {MAX_FILES} at a time" in text
    assert 'name="files"' in text
    assert "multiple" in text
