"""The document list page: tenant isolation, filters, pages, live status and export.

The page must show what the API shows, so most tests ask both and compare.
"""

import json
import re
from collections.abc import Iterator
from datetime import timedelta
from decimal import Decimal
from html import unescape

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import update

from invoiceflow.api.app import create_app
from invoiceflow.checks import CheckName
from invoiceflow.db.models import Document, DocumentStatus, Extraction, Role
from invoiceflow.extraction.schema import Invoice
from invoiceflow.review import ReasonCode, Route, Routing, RoutingReason
from invoiceflow.settings import Settings
from invoiceflow.storage.memory import MemoryStorage
from invoiceflow.web.documents import PAGE_SIZE
from tests.integration.helpers import Sessions, TestUser, new_user
from tests.integration.test_documents_read import T0, add_document, add_extraction
from tests.integration.test_web_auth import BASE, PAGE, sign_in, with_password

pytestmark = pytest.mark.anyio

ROW_ID = re.compile(r'<tr id="doc-([0-9a-f-]{36})"')


@pytest.fixture
def client(settings: Settings, sessionmaker: Sessions) -> Iterator[TestClient]:
    app = create_app(settings, probes=[], storage=MemoryStorage())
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


def invoice(number: str, total: str = "1210.00") -> Invoice:
    return Invoice(
        supplier_name="Nordwind Logistik GmbH",
        invoice_number=number,
        currency="EUR",
        subtotal=Decimal("1000.00"),
        tax=Decimal("210.00"),
        total=Decimal(total),
    )


async def set_status(sessions: Sessions, document: Document, status: DocumentStatus) -> None:
    async with sessions() as session:
        await session.execute(
            update(Document).where(Document.id == document.id).values(status=status)
        )
        await session.commit()


def row_ids(html: str) -> list[str]:
    return ROW_ID.findall(html)


def api_ids(client: TestClient, user: TestUser, query: str) -> list[str]:
    response = client.get(f"/documents?limit=100&{query}", headers=user.headers)
    assert response.status_code == 200
    return [item["id"] for item in response.json()["items"]]


# What the list shows -----------------------------------------------------------------------


async def test_the_list_shows_only_this_tenants_documents(
    signed_in: TestClient, admin: TestUser, sessionmaker: Sessions
) -> None:
    mine = await add_document(sessionmaker, admin, filename="mine.pdf")
    other = await new_user(sessionmaker, "admin@other.test", tenant="other")
    theirs = await add_document(sessionmaker, other, filename="theirs.pdf")

    page = signed_in.get("/app/documents", headers=PAGE)

    assert page.status_code == 200
    assert row_ids(page.text) == [str(mine.id)]
    assert "theirs.pdf" not in page.text
    assert signed_in.get(f"/app/documents/{theirs.id}/row").status_code == 404


async def test_a_row_shows_the_invoice_read_from_the_document(
    signed_in: TestClient, admin: TestUser, sessionmaker: Sessions
) -> None:
    document = await add_document(
        sessionmaker, admin, status=DocumentStatus.AUTO_APPROVED, filename="nordwind.pdf"
    )
    await add_extraction(sessionmaker, document, invoice("INV-2026-0042", "12345.6"), at=T0)

    text = unescape(signed_in.get("/app/documents", headers=PAGE).text)

    assert "INV-2026-0042" in text
    assert "nordwind.pdf" in text
    assert "Nordwind Logistik GmbH" in text
    assert "12,345.60" in text
    assert "Auto-approved" in text


async def test_a_document_in_review_lists_its_reasons(
    signed_in: TestClient, admin: TestUser, sessionmaker: Sessions
) -> None:
    document = await add_document(sessionmaker, admin, status=DocumentStatus.NEEDS_REVIEW)
    await add_extraction(sessionmaker, document, invoice("INV-1"), at=T0)
    routing = Routing(
        version="routing/v1",
        route=Route.NEEDS_REVIEW,
        reasons=[
            RoutingReason(code=ReasonCode.NEW_SUPPLIER, message="First invoice."),
            RoutingReason(
                code=ReasonCode.CHECK_FAILED,
                message="Lines do not add up.",
                check=CheckName.ARITHMETIC,
            ),
        ],
    )
    async with sessionmaker() as session:
        await session.execute(
            update(Extraction)
            .where(Extraction.document_id == document.id)
            .values(routing=routing.model_dump(mode="json"))
        )
        await session.commit()

    text = signed_in.get("/app/documents", headers=PAGE).text

    assert "Needs review" in text
    assert "new supplier, arithmetic" in text


# Filters and pages -------------------------------------------------------------------------


async def test_filters_give_the_same_documents_as_the_api(
    signed_in: TestClient, admin: TestUser, sessionmaker: Sessions
) -> None:
    statuses = [DocumentStatus.NEEDS_REVIEW, DocumentStatus.AUTO_APPROVED, DocumentStatus.QUEUED]
    for day in range(9):
        await add_document(
            sessionmaker, admin, at=T0 + timedelta(days=day), status=statuses[day % 3]
        )

    cases = [
        ("status=needs_review", "status=needs_review"),
        (
            "from=2026-12-03&to=2026-12-05",
            "created_from=2026-12-03T00:00:00Z&created_to=2026-12-06T00:00:00Z",
        ),
        (
            "status=auto_approved&from=2026-12-02",
            "status=auto_approved&created_from=2026-12-02T00:00:00Z",
        ),
    ]
    for page_query, api_query in cases:
        page = signed_in.get(f"/app/documents?{page_query}", headers=PAGE)
        assert row_ids(page.text) == api_ids(signed_in, admin, api_query), page_query


async def test_pages_follow_the_same_order_as_the_api_without_gaps(
    signed_in: TestClient, admin: TestUser, sessionmaker: Sessions
) -> None:
    for minute in range(PAGE_SIZE + 5):
        await add_document(sessionmaker, admin, at=T0 + timedelta(minutes=minute))

    first = signed_in.get("/app/documents", headers=PAGE).text
    older = re.search(r'href="(/app/documents\?cursor=[^"]+)"', first)
    assert older is not None
    second = signed_in.get(unescape(older.group(1)), headers=PAGE).text

    assert len(row_ids(first)) == PAGE_SIZE
    assert row_ids(first) + row_ids(second) == api_ids(signed_in, admin, "")
    assert "Older documents" not in second
    assert "Back to newest" in second


async def test_a_full_last_page_has_no_link_to_an_empty_one(
    signed_in: TestClient, admin: TestUser, sessionmaker: Sessions
) -> None:
    for minute in range(PAGE_SIZE):
        await add_document(sessionmaker, admin, at=T0 + timedelta(minutes=minute))

    text = signed_in.get("/app/documents", headers=PAGE).text

    assert len(row_ids(text)) == PAGE_SIZE
    assert "Older documents" not in text


async def test_tabs_count_each_status_within_the_dates(
    signed_in: TestClient, admin: TestUser, sessionmaker: Sessions
) -> None:
    await add_document(sessionmaker, admin, status=DocumentStatus.NEEDS_REVIEW)
    await add_document(sessionmaker, admin, status=DocumentStatus.NEEDS_REVIEW)
    await add_document(sessionmaker, admin, status=DocumentStatus.FAILED)
    await add_document(sessionmaker, admin, at=T0 - timedelta(days=3))

    text = signed_in.get("/app/documents?status=failed&from=2026-12-01", headers=PAGE).text
    tabs = re.findall(r'>\s*([A-Z][a-z-]+(?: [a-z]+)?) <span class="[^"]*">(\d+)</span>', text)

    assert tabs == [("All", "3"), ("Needs review", "2"), ("Failed", "1")]


@pytest.mark.parametrize("query", ["status=bogus", "from=yesterday", "cursor=not-a-cursor"])
async def test_a_broken_filter_in_the_url_is_ignored(
    signed_in: TestClient, admin: TestUser, sessionmaker: Sessions, query: str
) -> None:
    document = await add_document(sessionmaker, admin)

    page = signed_in.get(f"/app/documents?{query}", headers=PAGE)

    assert page.status_code == 200
    assert row_ids(page.text) == [str(document.id)]


# Live status -------------------------------------------------------------------------------


async def test_a_row_polls_until_its_document_is_done(
    signed_in: TestClient, admin: TestUser, sessionmaker: Sessions
) -> None:
    document = await add_document(sessionmaker, admin)
    row = f"/app/documents/{document.id}/row"
    headers = {"HX-Request": "true"}

    queued = signed_in.get(row, headers=headers)
    assert queued.status_code == 200
    assert f'hx-get="{row}"' in queued.text
    assert 'hx-trigger="every' in queued.text

    await set_status(sessionmaker, document, DocumentStatus.AUTO_APPROVED)
    done = signed_in.get(row, headers=headers)
    assert "Auto-approved" in done.text
    assert "hx-trigger" not in done.text


# Export ------------------------------------------------------------------------------------


async def test_export_gives_the_same_files_as_the_api(
    signed_in: TestClient, admin: TestUser, sessionmaker: Sessions
) -> None:
    for day in range(4):
        document = await add_document(
            sessionmaker,
            admin,
            at=T0 + timedelta(days=day),
            status=DocumentStatus.NEEDS_REVIEW if day % 2 else DocumentStatus.AUTO_APPROVED,
        )
        await add_extraction(sessionmaker, document, invoice(f"INV-{day}"), at=T0)

    page_filter = "status=needs_review&from=2026-12-01&to=2026-12-03"
    api_filter = (
        "status=needs_review&created_from=2026-12-01T00:00:00Z&created_to=2026-12-04T00:00:00Z"
    )
    for export_format in ("csv", "json"):
        page = signed_in.get(f"/app/export?format={export_format}&{page_filter}")
        api = signed_in.get(
            f"/documents/export?format={export_format}&{api_filter}", headers=admin.headers
        )
        assert page.status_code == 200
        assert api.status_code == 200
        assert page.content == api.content
        assert "attachment" in page.headers["content-disposition"]
    assert len(json.loads(page.content)) == 1


async def test_export_needs_a_signed_in_user(client: TestClient) -> None:
    response = client.get("/app/export?format=csv", headers=PAGE)

    assert response.status_code == 303
    assert response.headers["location"].startswith("/login")


async def test_export_of_another_tenant_is_empty(
    signed_in: TestClient, sessionmaker: Sessions
) -> None:
    other = await new_user(sessionmaker, "admin@other.test", tenant="other")
    await add_document(sessionmaker, other, filename="theirs.pdf")

    exported = signed_in.get("/app/export?format=json")

    assert exported.json() == []


# Empty states ------------------------------------------------------------------------------


async def test_an_empty_tenant_invites_the_admin_to_upload(signed_in: TestClient) -> None:
    text = signed_in.get("/app/documents", headers=PAGE).text

    assert "No invoices yet." in text
    assert 'href="/app/upload"' in text
    assert "/app/export" not in text


async def test_an_empty_tenant_tells_a_viewer_who_uploads(
    client: TestClient, admin: TestUser, sessionmaker: Sessions
) -> None:
    viewer = await new_user(sessionmaker, "viewer@acme.test", Role.VIEWER)
    await with_password(sessionmaker, viewer, "viewer@acme.test")
    sign_in(client, "viewer@acme.test")

    text = client.get("/app/documents", headers=PAGE).text

    assert "When an admin uploads invoices, they appear here." in text
    assert "Upload invoices" not in text


async def test_filters_with_no_match_offer_the_way_back(
    signed_in: TestClient, admin: TestUser, sessionmaker: Sessions
) -> None:
    await add_document(sessionmaker, admin)

    text = signed_in.get("/app/documents?status=rejected", headers=PAGE).text

    assert "No documents match these filters." in text
    assert 'href="/app/documents"' in text
