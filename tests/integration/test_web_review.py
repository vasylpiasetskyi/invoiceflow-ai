"""Review in the browser: the queue, corrections, approve, reject, the 409 and CSRF."""

import re
import uuid
from collections.abc import Iterator
from html import unescape

import pytest
from fastapi.testclient import TestClient
from httpx import Response

from invoiceflow.api.app import create_app
from invoiceflow.api.deps import get_today
from invoiceflow.db.models import AuditAction, DocumentStatus, Role
from invoiceflow.settings import Settings
from invoiceflow.storage.memory import MemoryStorage
from tests.integration.flow import (
    ANOTHER_INVOICE,
    TODAY,
    events,
    load_vendor_master,
    process,
    status_of,
)
from tests.integration.helpers import Sessions, TestUser, new_user
from tests.integration.test_web_auth import BASE, PAGE, csrf_of, sign_in, with_password

pytestmark = pytest.mark.anyio

ROW_ID = re.compile(r'<tr id="doc-([0-9a-f-]{36})"')
WRONG_TOTAL = {"total_amount": 999.99}  # the sample's lines and tax add up to 213.85


@pytest.fixture
def storage() -> MemoryStorage:
    return MemoryStorage()


@pytest.fixture
def client(
    settings: Settings, sessionmaker: Sessions, storage: MemoryStorage
) -> Iterator[TestClient]:
    app = create_app(settings, probes=[], storage=storage)
    app.state.sessionmaker = sessionmaker
    app.dependency_overrides[get_today] = lambda: TODAY  # the day the worker checked on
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


@pytest.fixture
async def in_review(sessionmaker: Sessions, storage: MemoryStorage, admin: TestUser) -> uuid.UUID:
    """The sample invoice with a wrong total: arithmetic fails, the supplier is new."""
    return await process(sessionmaker, storage, admin, "1612", **WRONG_TOTAL)


def act(client: TestClient, document_id: uuid.UUID, action: str, data: dict[str, str]) -> Response:
    form = {"csrf_token": csrf_of(client), **data}
    return client.post(f"/app/documents/{document_id}/{action}", data=form, headers=PAGE)


def fields_of(client: TestClient, document_id: uuid.UUID) -> dict[str, str]:
    """The correction form's current values, as the page fills them in."""
    text = client.get(f"/app/documents/{document_id}", headers=PAGE).text
    found = re.findall(r'<input id="fix-[a-z_]+" name="([a-z_]+)" value="([^"]*)"', text)
    return {name: unescape(value) for name, value in found}


def page(client: TestClient, url: str) -> str:
    response = client.get(url, headers=PAGE)
    assert response.status_code == 200
    return unescape(response.text)


# Queue -------------------------------------------------------------------------------------


async def test_the_queue_lists_this_tenants_documents_in_review_oldest_first(
    signed_in: TestClient, admin: TestUser, sessionmaker: Sessions, storage: MemoryStorage
) -> None:
    first = await process(sessionmaker, storage, admin, "1612", **WRONG_TOTAL)
    second = await process(sessionmaker, storage, admin, "1613")
    other = await new_user(sessionmaker, "admin@other.test", tenant="other")
    await load_vendor_master(sessionmaker, other)
    await process(sessionmaker, storage, other, "1612")

    text = page(signed_in, "/app/review")

    assert ROW_ID.findall(text) == [str(first), str(second)]
    assert "2 invoices wait for a person" in text
    assert "arithmetic, new supplier" in text


async def test_an_empty_queue_says_so(signed_in: TestClient) -> None:
    assert "Nothing to review." in page(signed_in, "/app/review")


# Correct -----------------------------------------------------------------------------------


async def test_a_correction_runs_the_checks_again_and_shows_the_result(
    signed_in: TestClient, sessionmaker: Sessions, admin: TestUser, in_review: uuid.UUID
) -> None:
    before = page(signed_in, f"/app/documents/{in_review}")
    assert re.search(r"Arithmetic</span>\s*<span[^>]*>Failed<", before)
    assert "<li>Arithmetic failed: total 999.99 is not" in before  # the title, not the code

    values = fields_of(signed_in, in_review)
    assert values["total"] == "999.99"
    response = act(signed_in, in_review, "corrections", {**values, "total": "213.85"})

    assert response.status_code == 303
    assert response.headers["location"] == f"/app/documents/{in_review}?done=corrected"
    after = page(signed_in, response.headers["location"])
    assert "Saved. The checks ran again and all pass." in after
    assert re.search(r"Arithmetic</span>\s*<span[^>]*>Passed<", after)
    assert "Corrected; the model read 999.99" in after
    assert "Changed Total." in after
    # Still in review: the supplier is new, and only a person decides.
    assert await status_of(sessionmaker, in_review) == DocumentStatus.NEEDS_REVIEW


async def test_a_document_with_nothing_left_flagged_says_so(
    signed_in: TestClient, sessionmaker: Sessions, storage: MemoryStorage, admin: TestUser
) -> None:
    known = await process(sessionmaker, storage, admin, "1613", **ANOTHER_INVOICE)
    assert act(signed_in, known, "approve", {}).status_code == 303
    document_id = await process(sessionmaker, storage, admin, "1612", **WRONG_TOTAL)
    values = fields_of(signed_in, document_id)

    response = act(signed_in, document_id, "corrections", {**values, "total": "213.85"})

    after = page(signed_in, response.headers["location"])
    assert "Nothing is flagged any more." in after
    assert "Why a person should look at it" not in after
    assert "Your decision" in after  # a person still decides


async def test_a_correction_that_still_fails_names_the_check(
    signed_in: TestClient, in_review: uuid.UUID
) -> None:
    values = fields_of(signed_in, in_review)

    response = act(signed_in, in_review, "corrections", {**values, "total": "500.00"})

    after = page(signed_in, response.headers["location"])
    assert "Saved. The checks ran again; still failing: Arithmetic." in after


async def test_an_invalid_field_is_shown_again_with_its_error_and_nothing_is_saved(
    signed_in: TestClient, sessionmaker: Sessions, admin: TestUser, in_review: uuid.UUID
) -> None:
    values = fields_of(signed_in, in_review)

    response = act(
        signed_in, in_review, "corrections", {**values, "total": "lots", "due_date": "soon"}
    )

    text = unescape(response.text)
    assert response.status_code == 422
    assert "Not saved: some fields are not valid." in text
    assert "Not a valid total." in text
    assert "Not a valid due date." in text
    assert 'name="total" value="lots"' in text  # what was typed stays
    assert re.search(r"<details[^>]*\bopen\b", text)
    actions = [event.action for event in await events(sessionmaker, admin, in_review)]
    assert AuditAction.CORRECTED not in actions


async def test_a_correction_that_changes_nothing_says_so(
    signed_in: TestClient, in_review: uuid.UUID
) -> None:
    response = act(signed_in, in_review, "corrections", fields_of(signed_in, in_review))

    assert response.status_code == 422
    assert "Nothing was saved: no field changed." in response.text


# Approve and reject ------------------------------------------------------------------------


async def test_approve_changes_the_status_and_the_trail(
    signed_in: TestClient, sessionmaker: Sessions, admin: TestUser, in_review: uuid.UUID
) -> None:
    response = act(signed_in, in_review, "approve", {"comment": "Total confirmed by phone."})

    assert response.status_code == 303
    assert await status_of(sessionmaker, in_review) == DocumentStatus.APPROVED
    last = (await events(sessionmaker, admin, in_review))[-1]
    assert last.action == AuditAction.APPROVED
    assert last.actor_id == admin.user_id
    assert last.details["comment"] == "Total confirmed by phone."
    text = page(signed_in, response.headers["location"])
    assert ">Approved.<" in text
    assert "Your decision" not in text


async def test_reject_needs_a_reason_and_then_changes_the_status(
    signed_in: TestClient, sessionmaker: Sessions, admin: TestUser, in_review: uuid.UUID
) -> None:
    empty = act(signed_in, in_review, "reject", {"reason": "  "})
    assert empty.status_code == 422
    assert "Not rejected: write the reason" in empty.text
    assert await status_of(sessionmaker, in_review) == DocumentStatus.NEEDS_REVIEW

    response = act(
        signed_in, in_review, "reject", {"reason": "Wrong total; asked for a credit note."}
    )

    assert response.status_code == 303
    assert await status_of(sessionmaker, in_review) == DocumentStatus.REJECTED
    last = (await events(sessionmaker, admin, in_review))[-1]
    assert last.action == AuditAction.REJECTED
    assert last.details["reason"] == "Wrong total; asked for a credit note."


async def test_a_decision_on_a_document_no_longer_in_review_shows_the_409_message(
    signed_in: TestClient, sessionmaker: Sessions, in_review: uuid.UUID
) -> None:
    assert act(signed_in, in_review, "approve", {}).status_code == 303

    for action, data in (
        ("reject", {"reason": "Too late"}),
        ("approve", {}),
        ("corrections", {"total": "1"}),
    ):
        response = act(signed_in, in_review, action, data)
        assert response.status_code == 409, action
        assert "Not saved: this document is approved now" in response.text
    assert await status_of(sessionmaker, in_review) == DocumentStatus.APPROVED


# Who may act -------------------------------------------------------------------------------


@pytest.mark.parametrize("action", ["corrections", "approve", "reject"])
async def test_every_action_needs_the_csrf_token(
    signed_in: TestClient, sessionmaker: Sessions, in_review: uuid.UUID, action: str
) -> None:
    response = signed_in.post(
        f"/app/documents/{in_review}/{action}",
        data={"reason": "x", "total": "1"},
        headers=PAGE,
    )

    assert response.status_code == 403
    assert await status_of(sessionmaker, in_review) == DocumentStatus.NEEDS_REVIEW


@pytest.mark.parametrize("action", ["corrections", "approve", "reject"])
async def test_a_viewer_gets_403(
    client: TestClient,
    sessionmaker: Sessions,
    admin: TestUser,
    in_review: uuid.UUID,
    action: str,
) -> None:
    viewer = await new_user(sessionmaker, "viewer@acme.test", Role.VIEWER)
    await with_password(sessionmaker, viewer, "viewer@acme.test")
    sign_in(client, "viewer@acme.test")

    response = act(client, in_review, action, {"reason": "x", "total": "1"})

    assert response.status_code == 403
    assert await status_of(sessionmaker, in_review) == DocumentStatus.NEEDS_REVIEW
    assert "Your decision" not in page(client, f"/app/documents/{in_review}")
    assert "1 invoice waits for a person" in page(client, "/app/review")  # it may read


async def test_another_tenants_document_is_not_found(
    signed_in: TestClient, sessionmaker: Sessions, storage: MemoryStorage
) -> None:
    other = await new_user(sessionmaker, "admin@other.test", tenant="other")
    await load_vendor_master(sessionmaker, other)
    theirs = await process(sessionmaker, storage, other, "1612")

    response = act(signed_in, theirs, "approve", {})

    assert response.status_code == 404
    assert await status_of(sessionmaker, theirs) == DocumentStatus.NEEDS_REVIEW
