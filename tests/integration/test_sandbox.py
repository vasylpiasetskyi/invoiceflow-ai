"""Visitor sandboxes: off by default, each one private, every limit refuses past it."""

import json
import re
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from html import unescape
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from invoiceflow.api.app import create_app
from invoiceflow.db.models import ApiKey, Document, Supplier, Tenant, User
from invoiceflow.llm.base import Usage
from invoiceflow.llm.budget import CallRecord, record_call
from invoiceflow.settings import Settings
from invoiceflow.storage.memory import MemoryStorage
from tests.integration.helpers import Sessions, new_user, queue_document
from tests.integration.test_web_auth import BASE, PAGE, SAME_SITE, csrf_of
from tests.pdfs import make_text_pdf

pytestmark = pytest.mark.anyio

BUTTON = "Try it with your own PDF"
BANNER = "Your sandbox."
VISITOR = "203.0.113.5"
OTHER_VISITOR = "203.0.113.6"
ROW_ID = re.compile(r'<tr id="doc-([0-9a-f-]{36})"')


@pytest.fixture
def storage() -> MemoryStorage:
    return MemoryStorage()


@contextmanager
def make_client(
    settings: Settings, sessions: Sessions, storage: MemoryStorage, **changes: Any
) -> Iterator[TestClient]:
    configured = settings.model_copy(
        update={"demo_uploads_enabled": True, "forwarded_allow_ips": "testclient", **changes}
    )
    app = create_app(configured, probes=[], storage=storage)
    app.state.sessionmaker = sessions
    with TestClient(app, base_url=BASE, follow_redirects=False) as client:
        yield client


def open_sandbox(client: TestClient, ip: str = VISITOR, **headers: str) -> Any:
    return client.post("/sandbox", headers={"X-Forwarded-For": ip} | SAME_SITE | PAGE | headers)


def upload(client: TestClient, *numbers: str, ip: str = VISITOR) -> str:
    response = client.post(
        "/app/upload",
        data={"csrf_token": csrf_of(client)},
        files=[
            (
                "files",
                (f"{n}.pdf", make_text_pdf(["INVOICE", f"Invoice number: {n}"]), "application/pdf"),
            )
            for n in numbers
        ],
        headers=PAGE | {"X-Forwarded-For": ip},
    )
    assert response.status_code == 200
    return unescape(response.text)


async def sandboxes(sessions: Sessions) -> list[Tenant]:
    async with sessions() as session:
        return list(await session.scalars(select(Tenant).where(Tenant.expires_at.is_not(None))))


async def count(sessions: Sessions, model: Any, **where: Any) -> int:
    async with sessions() as session:
        query = select(func.count()).select_from(model).filter_by(**where)
        return await session.scalar(query) or 0


# Off by default ----------------------------------------------------------------------


async def test_disabled_there_is_no_button_and_no_sandbox(
    settings: Settings, sessionmaker: Sessions, storage: MemoryStorage
) -> None:
    with make_client(settings, sessionmaker, storage, demo_uploads_enabled=False) as client:
        assert BUTTON not in client.get("/").text
        assert open_sandbox(client).status_code == 404

    assert await sandboxes(sessionmaker) == []


def test_disabled_is_the_default() -> None:
    assert Settings.model_fields["demo_uploads_enabled"].default is False


# Opening one -------------------------------------------------------------------------


async def test_a_visitor_gets_a_private_tenant_an_admin_session_and_the_master_data(
    settings: Settings, sessionmaker: Sessions, storage: MemoryStorage
) -> None:
    with make_client(settings, sessionmaker, storage) as client:
        assert BUTTON in client.get("/").text

        response = open_sandbox(client)

        assert response.status_code == 303
        assert response.headers["location"] == "/app/upload"
        page = client.get("/app/upload", headers=PAGE).text
        assert BANNER in page
        assert "Do not upload real invoices or personal data." in page
        assert "data-sandbox-note" in page
        assert f"Your sandbox holds up to {settings.sandbox_max_files} files." in page
        assert "Sandbox visitor" in page

    [tenant] = await sandboxes(sessionmaker)
    assert tenant.name.startswith("sandbox-")
    assert tenant.created_from_ip == VISITOR
    assert tenant.expires_at is not None
    expected = datetime.now(UTC) + timedelta(hours=settings.sandbox_retention_hours)
    assert abs(tenant.expires_at - expected) < timedelta(minutes=1)

    async with sessionmaker() as session:
        [user] = (await session.scalars(select(User).where(User.tenant_id == tenant.id))).all()
    assert (user.role, user.password_hash) == ("admin", None)
    assert await count(sessionmaker, ApiKey, tenant_id=tenant.id) == 0
    suppliers = json.loads((Path(settings.demo_dataset_dir) / "suppliers.json").read_text())
    assert await count(sessionmaker, Supplier, tenant_id=tenant.id) == len(suppliers)


async def test_the_session_ends_no_later_than_the_sandbox(
    settings: Settings, sessionmaker: Sessions, storage: MemoryStorage
) -> None:
    with make_client(
        settings, sessionmaker, storage, session_max_age_hours=48, sandbox_retention_hours=24
    ) as client:
        response = open_sandbox(client)

    assert "Max-Age=86400" in response.headers["set-cookie"]


async def test_opening_a_sandbox_needs_a_request_from_this_site(
    settings: Settings, sessionmaker: Sessions, storage: MemoryStorage
) -> None:
    with make_client(settings, sessionmaker, storage) as client:
        response = client.post("/sandbox", headers={"Origin": "https://elsewhere.example"})

    assert response.status_code == 403
    assert await sandboxes(sessionmaker) == []


# The limits --------------------------------------------------------------------------


async def test_a_sandbox_holds_its_maximum_of_files(
    settings: Settings, sessionmaker: Sessions, storage: MemoryStorage
) -> None:
    with make_client(settings, sessionmaker, storage, sandbox_max_files=2) as client:
        open_sandbox(client)
        page = upload(client, "1", "2", "3")

    assert "A sandbox holds at most 2 files, and this one is full." in page
    [tenant] = await sandboxes(sessionmaker)
    assert await count(sessionmaker, Document, tenant_id=tenant.id) == 2


async def test_an_address_has_a_daily_maximum_of_files_over_its_sandboxes(
    settings: Settings, sessionmaker: Sessions, storage: MemoryStorage
) -> None:
    limits = {"sandbox_max_files": 2, "sandbox_max_files_per_ip_per_day": 3}
    with make_client(settings, sessionmaker, storage, **limits) as first:
        open_sandbox(first)
        upload(first, "1", "2")
    with make_client(settings, sessionmaker, storage, **limits) as second:
        open_sandbox(second)
        page = upload(second, "3", "4")

    assert "Sandboxes from this address took 3 files today" in page
    assert await count(sessionmaker, Document) == 3


async def test_an_address_has_a_daily_maximum_of_sandboxes(
    settings: Settings, sessionmaker: Sessions, storage: MemoryStorage
) -> None:
    with make_client(settings, sessionmaker, storage, sandbox_max_per_ip_per_day=2) as client:
        assert open_sandbox(client).status_code == 303
        assert open_sandbox(client).status_code == 303

        refused = open_sandbox(client)
        assert refused.status_code == 429
        assert "This address has opened 2 sandboxes today" in unescape(refused.text)

        # Another visitor is not affected.
        assert open_sandbox(client, OTHER_VISITOR).status_code == 303

    assert len(await sandboxes(sessionmaker)) == 3


async def test_yesterdays_sandboxes_do_not_count_today(
    settings: Settings, sessionmaker: Sessions, storage: MemoryStorage
) -> None:
    with make_client(settings, sessionmaker, storage, sandbox_max_per_ip_per_day=1) as client:
        assert open_sandbox(client).status_code == 303
        async with sessionmaker() as session:
            [tenant] = (
                await session.scalars(select(Tenant).where(Tenant.expires_at.is_not(None)))
            ).all()
            tenant.created_at = tenant.created_at - timedelta(days=1)
            await session.commit()

        assert open_sandbox(client).status_code == 303


async def spend_the_budget(sessions: Sessions, cap: Decimal) -> None:
    async with sessions() as session:
        await record_call(
            session,
            CallRecord("fake-model", "extraction-v1", 1, "ok", Usage(1, 1), cap, 1.0),
            tenant_id=None,
            document_id=None,
            at=datetime.now(UTC),
        )
        await session.commit()


async def test_at_the_spend_cap_sandboxes_and_their_uploads_are_closed(
    settings: Settings, sessionmaker: Sessions, storage: MemoryStorage
) -> None:
    cap = Decimal("1.00")
    with make_client(settings, sessionmaker, storage, llm_daily_spend_cap_usd=cap) as client:
        assert open_sandbox(client).status_code == 303
        await spend_the_budget(sessionmaker, cap)

        page = upload(client, "1")
        assert "Sandbox uploads are closed until 00:00 UTC" in page

        refused = open_sandbox(client, OTHER_VISITOR)
        assert refused.status_code == 503
        assert "Sandboxes are closed until 00:00 UTC" in unescape(refused.text)

    assert await count(sessionmaker, Document) == 0


# Privacy ------------------------------------------------------------------------------


async def test_a_sandbox_sees_neither_the_demo_nor_another_sandbox(
    settings: Settings, sessionmaker: Sessions, storage: MemoryStorage
) -> None:
    demo_user = await new_user(sessionmaker, "seed@demo.invalid", tenant="demo")
    demo_doc = await queue_document(sessionmaker, storage, demo_user, title="demo")
    with make_client(settings, sessionmaker, storage) as other:
        open_sandbox(other, OTHER_VISITOR)
        [other_doc] = ROW_ID.findall(upload(other, "other", ip=OTHER_VISITOR))

    with make_client(settings, sessionmaker, storage) as client:
        open_sandbox(client)
        listing = client.get("/app/documents", headers=PAGE).text
        assert ROW_ID.findall(listing) == []
        for document_id in (str(demo_doc), other_doc):
            assert client.get(f"/app/documents/{document_id}", headers=PAGE).status_code == 404
            assert client.get(f"/app/documents/{document_id}/file").status_code == 404
