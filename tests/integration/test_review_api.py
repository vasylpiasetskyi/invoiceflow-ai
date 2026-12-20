"""The review API: queue, corrections, approve and reject, on a real Postgres."""

import asyncio
import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from invoiceflow.api.app import create_app
from invoiceflow.api.deps import get_today
from invoiceflow.db.models import Correction, DocumentStatus, Role
from invoiceflow.documents.review import NotInReviewError, approve_document
from invoiceflow.llm.fake import FakeProvider
from invoiceflow.settings import Settings
from invoiceflow.storage.memory import MemoryStorage
from tests.answers import answer
from tests.integration.flow import (
    ANOTHER_INVOICE,
    TODAY,
    latest,
    load_vendor_master,
    make_worker,
    outcomes,
    process,
    review,
    route_codes,
    status_of,
)
from tests.integration.helpers import Sessions, TestUser, new_user, queue_document

pytestmark = pytest.mark.anyio

WRONG_TOTAL = {"total_amount": 223.85}  # subtotal 199.86 + tax 13.99 = 213.85


@pytest.fixture
async def admin(sessionmaker: Sessions) -> TestUser:
    user = await new_user(sessionmaker, "admin@example.com")
    await load_vendor_master(sessionmaker, user)
    return user


@pytest.fixture
async def viewer(sessionmaker: Sessions, admin: TestUser) -> TestUser:
    return await new_user(sessionmaker, "viewer@example.com", role=Role.VIEWER)


@pytest.fixture
async def outsider(sessionmaker: Sessions) -> TestUser:
    return await new_user(sessionmaker, "other@example.com", tenant="other")


@pytest.fixture
def storage() -> MemoryStorage:
    return MemoryStorage()


@pytest.fixture
def client(
    settings: Settings, sessionmaker: Sessions, storage: MemoryStorage
) -> Iterator[TestClient]:
    app = create_app(settings, probes=[], storage=storage)
    app.state.sessionmaker = sessionmaker
    app.dependency_overrides[get_today] = lambda: TODAY
    with TestClient(app) as test_client:
        yield test_client


def post(client: TestClient, user: TestUser, path: str, body: Any = None) -> Any:
    return client.post(path, headers=user.headers, json=body)


async def corrections(sessions: Sessions, document_id: uuid.UUID) -> list[Correction]:
    async with sessions() as session:
        found = await session.scalars(
            select(Correction).where(Correction.document_id == document_id)
        )
        return list(found)


# The queue ---------------------------------------------------------------------------


async def test_the_queue_lists_documents_in_review_oldest_first_with_reasons(
    sessionmaker: Sessions, storage: MemoryStorage, admin: TestUser, client: TestClient
) -> None:
    first = await process(sessionmaker, storage, admin, "first")
    await review(sessionmaker, admin, first, DocumentStatus.APPROVED)
    auto = await process(sessionmaker, storage, admin, "auto", **ANOTHER_INVOICE)
    wrong = await process(
        sessionmaker, storage, admin, "wrong", invoice_number="1614", **WRONG_TOTAL
    )
    duplicate = await process(sessionmaker, storage, admin, "copy")  # of "first"
    assert await status_of(sessionmaker, auto) == DocumentStatus.AUTO_APPROVED

    page = client.get("/review?limit=1", headers=admin.headers).json()
    rest = client.get(f"/review?limit=1&cursor={page['next_cursor']}", headers=admin.headers).json()

    assert [item["id"] for item in page["items"] + rest["items"]] == [str(wrong), str(duplicate)]
    assert rest["next_cursor"] is None
    [item] = page["items"]
    assert item["status"] == "needs_review"
    assert item["reasons"] == [
        {
            "code": "check_failed",
            "message": "arithmetic failed: total 223.85 is not subtotal 199.86 + tax 13.99 "
            "= 213.85",
            "check": "arithmetic",
        }
    ]


async def test_the_queue_shows_only_the_tenants_documents(
    sessionmaker: Sessions,
    storage: MemoryStorage,
    admin: TestUser,
    viewer: TestUser,
    outsider: TestUser,
    client: TestClient,
) -> None:
    await process(sessionmaker, storage, admin, "first")

    assert len(client.get("/review", headers=viewer.headers).json()["items"]) == 1
    assert client.get("/review", headers=outsider.headers).json()["items"] == []


# Corrections -------------------------------------------------------------------------


async def test_a_correction_is_stored_rechecked_and_clears_the_failed_check(
    sessionmaker: Sessions, storage: MemoryStorage, admin: TestUser, client: TestClient
) -> None:
    document_id = await process(sessionmaker, storage, admin, "wrong", **WRONG_TOTAL)
    model_run = await latest(sessionmaker, document_id)
    assert outcomes(model_run)["arithmetic"] == "failed"

    response = post(client, admin, f"/documents/{document_id}/corrections", {"total": "213.85"})

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "needs_review"  # until someone approves
    assert body["extraction"]["source"] == "review"
    assert body["extraction"]["invoice"]["total"] == "213.85"
    assert {r["name"]: r["outcome"] for r in body["checks"]["results"]}["arithmetic"] == "passed"
    assert [reason["code"] for reason in body["routing"]["reasons"]] == ["new_supplier"]
    corrected = body["audit"][-1]
    assert (corrected["action"], corrected["actor_id"]) == ("corrected", str(admin.user_id))
    assert corrected["details"]["changes"] == [{"field": "total", "old": "223.85", "new": "213.85"}]
    # One row per changed field, pointing at the review extraction.
    [row] = await corrections(sessionmaker, document_id)
    assert (row.field, row.old_value, row.new_value) == ("total", "223.85", "213.85")
    assert str(row.extraction_id) == corrected["details"]["extraction_id"]
    assert row.actor_id == admin.user_id
    # The model's run is kept as it was.
    async with sessionmaker() as session:
        kept = await session.get_one(type(model_run), model_run.id)
    assert (kept.source, kept.invoice["total"]) == ("model", "223.85")


async def test_line_items_are_replaced_as_a_whole(
    sessionmaker: Sessions, storage: MemoryStorage, admin: TestUser, client: TestClient
) -> None:
    document_id = await process(sessionmaker, storage, admin, "first")
    line = answer()["line_items"][0]
    lines = [
        {**line, "quantity": "1", "amount": "99.93"},
        {**line, "quantity": "1", "amount": "99.93"},
    ]

    body = post(
        client, admin, f"/documents/{document_id}/corrections", {"line_items": lines}
    ).json()

    assert len(body["extraction"]["invoice"]["line_items"]) == 2
    assert [row.field for row in await corrections(sessionmaker, document_id)] == ["line_items"]


async def test_an_invoice_can_be_typed_in_after_an_invalid_answer(
    sessionmaker: Sessions, storage: MemoryStorage, admin: TestUser, client: TestClient
) -> None:
    document_id = await queue_document(sessionmaker, storage, admin)
    provider = FakeProvider.from_texts(["not json", "still not json"])
    await make_worker(sessionmaker, storage, provider).run_once()
    assert route_codes(await latest(sessionmaker, document_id)) == ["extraction_invalid"]

    body = post(
        client,
        admin,
        f"/documents/{document_id}/corrections",
        {"supplier_name": "Corrisand Cleaning GmbH", "invoice_number": "1612"},
    ).json()

    assert body["extraction"]["invoice"]["invoice_number"] == "1612"
    assert body["checks"] is not None  # the typed-in invoice is checked like any other
    fields = sorted(row.field for row in await corrections(sessionmaker, document_id))
    assert fields == ["invoice_number", "supplier_name"]


@pytest.mark.parametrize(
    ("body", "detail"),
    [
        ({}, "no field changes its value"),
        ({"total": "223.85"}, "no field changes its value"),  # the value it already has
        ({"totl": "1.00"}, None),  # not a field
        ({"currency": "euros"}, None),  # not a currency code
    ],
)
async def test_a_correction_that_changes_nothing_or_is_invalid_is_422(
    sessionmaker: Sessions,
    storage: MemoryStorage,
    admin: TestUser,
    client: TestClient,
    body: dict[str, Any],
    detail: str | None,
) -> None:
    document_id = await process(sessionmaker, storage, admin, "wrong", **WRONG_TOTAL)

    response = post(client, admin, f"/documents/{document_id}/corrections", body)

    assert response.status_code == 422
    if detail:
        assert response.json()["detail"] == detail
    assert await corrections(sessionmaker, document_id) == []


# Approve and reject ------------------------------------------------------------------


async def test_approve_records_the_reviewer_the_comment_and_the_failing_checks(
    sessionmaker: Sessions, storage: MemoryStorage, admin: TestUser, client: TestClient
) -> None:
    document_id = await process(sessionmaker, storage, admin, "wrong", **WRONG_TOTAL)

    response = post(
        client, admin, f"/documents/{document_id}/approve", {"comment": "agreed by phone"}
    )

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "approved"
    event = body["audit"][-1]
    assert (event["action"], event["status_before"], event["status_after"]) == (
        "approved",
        "needs_review",
        "approved",
    )
    assert event["actor_id"] == str(admin.user_id)
    assert event["details"] == {"comment": "agreed by phone", "failed_checks": ["arithmetic"]}


async def test_approve_needs_no_body(
    sessionmaker: Sessions, storage: MemoryStorage, admin: TestUser, client: TestClient
) -> None:
    document_id = await process(sessionmaker, storage, admin, "first")

    response = client.post(f"/documents/{document_id}/approve", headers=admin.headers)

    assert response.status_code == 200
    assert response.json()["audit"][-1]["details"] == {"failed_checks": []}


async def test_reject_needs_a_reason(
    sessionmaker: Sessions, storage: MemoryStorage, admin: TestUser, client: TestClient
) -> None:
    document_id = await process(sessionmaker, storage, admin, "first")

    assert post(client, admin, f"/documents/{document_id}/reject", {}).status_code == 422
    assert (
        post(client, admin, f"/documents/{document_id}/reject", {"reason": ""}).status_code == 422
    )
    response = post(client, admin, f"/documents/{document_id}/reject", {"reason": "not ours"})

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "rejected"
    assert body["audit"][-1]["details"] == {"reason": "not ours", "failed_checks": []}


@pytest.mark.parametrize(
    ("action", "body"),
    [("approve", None), ("reject", {"reason": "x"}), ("corrections", {"total": "1.00"})],
)
async def test_actions_work_only_in_review(
    sessionmaker: Sessions,
    storage: MemoryStorage,
    admin: TestUser,
    client: TestClient,
    action: str,
    body: Any,
) -> None:
    decided = await process(sessionmaker, storage, admin, "decided")
    await review(sessionmaker, admin, decided, DocumentStatus.APPROVED)
    queued = await queue_document(sessionmaker, storage, admin, title="queued")  # no worker

    for document_id, current in ((queued, "queued"), (decided, "approved")):
        response = post(client, admin, f"/documents/{document_id}/{action}", body)
        assert response.status_code == 409
        assert response.json()["detail"] == f"the document is {current}, not needs_review"
    assert await status_of(sessionmaker, queued) == DocumentStatus.QUEUED
    assert await status_of(sessionmaker, decided) == DocumentStatus.APPROVED


async def test_two_approvals_at_once_give_one_success(
    sessionmaker: Sessions, storage: MemoryStorage, admin: TestUser
) -> None:
    """Both wait on the document's row lock; the second then sees it approved."""
    document_id = await process(sessionmaker, storage, admin, "first")

    async def approve() -> str:
        async with sessionmaker() as session:
            try:
                await approve_document(
                    session,
                    tenant_id=admin.tenant_id,
                    document_id=document_id,
                    actor_id=admin.user_id,
                )
            except NotInReviewError:
                return "conflict"
            return "approved"

    results = await asyncio.wait_for(asyncio.gather(approve(), approve()), 5)

    assert sorted(results) == ["approved", "conflict"]


# Who may act -------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("action", "body"),
    [("approve", None), ("reject", {"reason": "x"}), ("corrections", {"total": "1.00"})],
)
async def test_a_viewer_gets_403_and_another_tenant_gets_404(
    sessionmaker: Sessions,
    storage: MemoryStorage,
    admin: TestUser,
    viewer: TestUser,
    outsider: TestUser,
    client: TestClient,
    action: str,
    body: Any,
) -> None:
    document_id = await process(sessionmaker, storage, admin, "first")
    path = f"/documents/{document_id}/{action}"

    assert post(client, viewer, path, body).status_code == 403
    assert post(client, outsider, path, body).status_code == 404
    assert post(client, admin, f"/documents/{uuid.uuid4()}/{action}", body).status_code == 404
    assert await status_of(sessionmaker, document_id) == DocumentStatus.NEEDS_REVIEW
    assert await corrections(sessionmaker, document_id) == []
