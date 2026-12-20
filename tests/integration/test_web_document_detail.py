"""The document detail page: every section for an auto-approved, a reviewed and a failed
document; tenant isolation; the PDF by a presigned link for this document's key only.

Documents go through the real worker (with a fake LLM) and the review API, so the page
shows what the app stores, not rows made up for the test.
"""

import re
import uuid
from collections.abc import Iterator
from html import unescape
from urllib.parse import quote

import pytest
from fastapi.testclient import TestClient

from invoiceflow.api.app import create_app
from invoiceflow.db.models import Document, DocumentStatus, Role
from invoiceflow.llm.fake import FakeProvider
from invoiceflow.settings import Settings
from invoiceflow.storage.memory import MemoryStorage
from invoiceflow.web.document_detail import _STAMPS
from invoiceflow.web.documents import IN_PROGRESS
from tests.answers import text as answer_text
from tests.integration.flow import ANOTHER_INVOICE, load_vendor_master, make_worker, process
from tests.integration.helpers import Sessions, TestUser, new_user, queue_document
from tests.integration.test_web_auth import BASE, PAGE, sign_in, with_password
from tests.pdfs import make_pdf

pytestmark = pytest.mark.anyio

STORAGE_ORIGIN = "https://storage.test"


class LinkedStorage(MemoryStorage):
    """Memory storage that signs links the way S3 does: an http(s) URL with the key."""

    async def presigned_url(self, key: str, *, expires_in: int) -> str:
        return f"{STORAGE_ORIGIN}/invoices/{quote(key)}?X-Amz-Expires={expires_in}"


@pytest.fixture
def storage() -> LinkedStorage:
    return LinkedStorage()


@pytest.fixture
def client(
    settings: Settings, sessionmaker: Sessions, storage: LinkedStorage
) -> Iterator[TestClient]:
    app = create_app(settings, probes=[], storage=storage)
    app.state.sessionmaker = sessionmaker
    with TestClient(app, base_url=BASE, follow_redirects=False) as test_client:
        yield test_client


@pytest.fixture
async def admin(sessionmaker: Sessions) -> TestUser:
    user = await new_user(sessionmaker, "admin@acme.test")
    await load_vendor_master(sessionmaker, user)
    return await with_password(sessionmaker, user, "admin@acme.test")


@pytest.fixture
def signed_in(client: TestClient, admin: TestUser) -> TestClient:
    assert sign_in(client, "admin@acme.test").status_code == 303
    return client


def page_text(client: TestClient, document_id: uuid.UUID) -> str:
    response = client.get(f"/app/documents/{document_id}", headers=PAGE)
    assert response.status_code == 200
    return unescape(response.text)


async def storage_key(sessions: Sessions, document_id: uuid.UUID) -> str:
    async with sessions() as session:
        return (await session.get_one(Document, document_id)).storage_key


async def test_an_auto_approved_document_shows_every_section(
    signed_in: TestClient, admin: TestUser, sessionmaker: Sessions, storage: LinkedStorage
) -> None:
    # The supplier's first invoice goes to review; once approved, the next one passes.
    first = await process(sessionmaker, storage, admin, "1612")
    signed_in.post(f"/documents/{first}/approve", headers=admin.headers).raise_for_status()
    document_id = await process(sessionmaker, storage, admin, "1613", **ANOTHER_INVOICE)

    text = page_text(signed_in, document_id)

    assert re.search(r'class="stamp[^"]*text-ok[^"]*">Auto-approved<', text)
    for shown in ("Corrisand Cleaning GmbH", "DE218401107", "1613", "PO-2026-07042", "106.93"):
        assert shown in text
    assert "Carpet deep clean per room, large" in text
    for check in ("Required fields", "Arithmetic", "Dates", "PO match", "Duplicate"):
        assert check in text
    assert "Failed</span>" not in text
    assert "fake-model" in text
    assert "extraction-v1" in text
    for step in ("Uploaded", "Processing started", "Routed: auto-approved"):
        assert step in text
    assert "by Worker" in text
    assert "Why a person should look at it" not in text
    assert "Corrected; the model read" not in text


async def test_a_reviewed_document_shows_its_reasons_correction_and_decision(
    signed_in: TestClient, admin: TestUser, sessionmaker: Sessions, storage: LinkedStorage
) -> None:
    document_id = await process(sessionmaker, storage, admin, "1612")

    in_review = page_text(signed_in, document_id)
    assert "Why a person should look at it" in in_review
    assert "First invoice from this supplier" in in_review
    assert 'class="stamp' in in_review
    assert ">Needs review<" in in_review

    corrected = signed_in.post(
        f"/documents/{document_id}/corrections",
        headers=admin.headers,
        json={"supplier_tax_id": "DE218401108"},
    )
    assert corrected.status_code == 200
    approved = signed_in.post(
        f"/documents/{document_id}/approve",
        headers=admin.headers,
        json={"comment": "Checked against the supplier's letter."},
    )
    assert approved.status_code == 200

    text = page_text(signed_in, document_id)

    assert ">Approved<" in text
    assert "DE218401108" in text
    assert "Corrected; the model read DE218401107" in text
    assert "Changed Supplier tax ID." in text
    assert "Checked against the supplier's letter." in text
    assert "by admin@acme.test" in text
    assert "Why a person should look at it" not in text  # decided: no longer a question


async def test_a_failed_document_shows_the_error_and_no_fields(
    signed_in: TestClient, admin: TestUser, sessionmaker: Sessions, storage: LinkedStorage
) -> None:
    document_id = await queue_document(sessionmaker, storage, admin, data=make_pdf())
    await make_worker(sessionmaker, storage, FakeProvider([])).run_once()

    text = page_text(signed_in, document_id)

    assert ">Failed<" in text
    assert "This document could not be processed." in text
    assert "What was read" not in text
    assert "Checks" not in text
    assert "Uploaded" in text


async def test_a_queued_document_updates_itself_until_done(
    signed_in: TestClient, admin: TestUser, sessionmaker: Sessions, storage: LinkedStorage
) -> None:
    document_id = await queue_document(sessionmaker, storage, admin, title="1612")
    poll = f'hx-get="/app/documents/{document_id}" hx-trigger="every 3s" hx-select="#detail"'

    assert poll in signed_in.get(f"/app/documents/{document_id}", headers=PAGE).text

    provider = FakeProvider.from_texts([answer_text()])
    await make_worker(sessionmaker, storage, provider).run_once()

    poll_answer = signed_in.get(f"/app/documents/{document_id}", headers={"HX-Request": "true"})
    assert poll_answer.headers["HX-Refresh"] == "true"  # reload once, for the stamp
    reloaded = signed_in.get(f"/app/documents/{document_id}", headers=PAGE)
    assert "hx-trigger" not in reloaded.text
    assert "HX-Refresh" not in reloaded.headers


async def test_another_tenants_document_is_not_found(
    signed_in: TestClient, sessionmaker: Sessions, storage: LinkedStorage
) -> None:
    other = await new_user(sessionmaker, "admin@other.test", tenant="other")
    theirs = await queue_document(sessionmaker, storage, other)

    page = signed_in.get(f"/app/documents/{theirs}", headers=PAGE)
    file = signed_in.get(f"/app/documents/{theirs}/file", headers=PAGE)

    assert page.status_code == 404
    assert file.status_code == 404
    assert await storage_key(sessionmaker, theirs) not in page.text + file.text


async def test_the_pdf_is_a_presigned_link_for_this_documents_key_only(
    signed_in: TestClient, admin: TestUser, sessionmaker: Sessions, storage: LinkedStorage
) -> None:
    mine = await queue_document(sessionmaker, storage, admin, title="1612")
    other = await queue_document(sessionmaker, storage, admin, title="1613")
    key = quote(await storage_key(sessionmaker, mine))

    page = signed_in.get(f"/app/documents/{mine}", headers=PAGE)
    file = signed_in.get(f"/app/documents/{mine}/file")

    frames = re.findall(r'<iframe src="([^"#]+)#', page.text)
    assert [unescape(src) for src in frames] == [
        f"{STORAGE_ORIGIN}/invoices/{key}?X-Amz-Expires=300"
    ]
    assert quote(await storage_key(sessionmaker, other)) not in page.text
    assert file.status_code == 303
    assert file.headers["location"] == f"{STORAGE_ORIGIN}/invoices/{key}?X-Amz-Expires=300"


async def test_only_the_detail_page_may_frame_the_storage_host(
    signed_in: TestClient, admin: TestUser, sessionmaker: Sessions, storage: LinkedStorage
) -> None:
    document_id = await queue_document(sessionmaker, storage, admin)

    detail = signed_in.get(f"/app/documents/{document_id}", headers=PAGE)
    listing = signed_in.get("/app/documents", headers=PAGE)

    assert f"frame-src {STORAGE_ORIGIN};" in detail.headers["content-security-policy"]
    assert "frame-ancestors 'none'" in detail.headers["content-security-policy"]
    assert "frame-src 'none'" in listing.headers["content-security-policy"]


async def test_a_signed_out_visitor_is_sent_to_sign_in(
    client: TestClient, admin: TestUser, sessionmaker: Sessions, storage: LinkedStorage
) -> None:
    document_id = await queue_document(sessionmaker, storage, admin)

    for path in (f"/app/documents/{document_id}", f"/app/documents/{document_id}/file"):
        response = client.get(path, headers=PAGE)
        assert response.status_code == 303
        assert response.headers["location"].startswith("/login")


async def test_a_viewer_sees_the_page_too(
    client: TestClient, admin: TestUser, sessionmaker: Sessions, storage: LinkedStorage
) -> None:
    document_id = await queue_document(sessionmaker, storage, admin)
    viewer = await new_user(sessionmaker, "viewer@acme.test", Role.VIEWER)
    await with_password(sessionmaker, viewer, "viewer@acme.test")
    sign_in(client, "viewer@acme.test")

    assert client.get(f"/app/documents/{document_id}", headers=PAGE).status_code == 200


def test_statuses_without_a_stamp_are_the_ones_still_in_progress() -> None:
    assert set(DocumentStatus) - set(_STAMPS) == IN_PROGRESS
