"""The "processing is paused" notice on the pages and in /ready."""

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient

from invoiceflow.api.app import create_app
from invoiceflow.llm.base import Usage
from invoiceflow.llm.budget import CallRecord, record_call
from invoiceflow.settings import Settings
from invoiceflow.storage.memory import MemoryStorage
from tests.integration.helpers import Sessions, new_user
from tests.integration.test_web_auth import BASE, PAGE, csrf_of, sign_in, with_password
from tests.pdfs import make_text_pdf

pytestmark = pytest.mark.anyio

CAP = Decimal("1.00")
BANNER = "Processing is paused until 00:00 UTC."
UPLOAD_NOTE = "Uploads wait until 00:00 UTC."
PUBLIC_PAGES = ["/", "/login"]
SIGNED_IN_PAGES = ["/app/documents", "/app/review", "/app/upload"]


def make_client(settings: Settings, sessions: Sessions, cap: Decimal | None) -> TestClient:
    app = create_app(
        settings.model_copy(update={"llm_daily_spend_cap_usd": cap}),
        probes=[],
        storage=MemoryStorage(),
    )
    app.state.sessionmaker = sessions
    return TestClient(app, base_url=BASE, follow_redirects=False)


@pytest.fixture
def client(settings: Settings, sessionmaker: Sessions) -> Iterator[TestClient]:
    with make_client(settings, sessionmaker, CAP) as test_client:
        yield test_client


async def sign_in_admin(client: TestClient, sessions: Sessions) -> None:
    user = await new_user(sessions, "admin@acme.test")
    await with_password(sessions, user, "admin@acme.test")
    assert sign_in(client, "admin@acme.test").status_code == 303


def pages(client: TestClient, paths: list[str]) -> dict[str, str]:
    texts = {}
    for path in paths:
        response = client.get(path)
        assert response.status_code == 200, path
        texts[path] = response.text
    return texts


async def spend(sessions: Sessions, cost: Decimal, at: datetime | None = None) -> None:
    async with sessions() as session:
        await record_call(
            session,
            CallRecord("fake-model", "extraction-v1", 1, "ok", Usage(1, 1), cost, 1.0),
            tenant_id=None,
            document_id=None,
            at=at or datetime.now(UTC),
        )
        await session.commit()


async def test_below_the_cap_no_page_says_paused(
    client: TestClient, sessionmaker: Sessions
) -> None:
    await spend(sessionmaker, CAP - Decimal("0.01"))

    shown = pages(client, PUBLIC_PAGES)
    await sign_in_admin(client, sessionmaker)
    shown |= pages(client, SIGNED_IN_PAGES)

    for path, text in shown.items():
        assert BANNER not in text, path
    assert UPLOAD_NOTE not in shown["/app/upload"]
    assert client.get("/ready").json()["llm_budget"] == "ok"


async def test_at_the_cap_every_page_says_paused_and_ready_stays_200(
    client: TestClient, sessionmaker: Sessions
) -> None:
    await spend(sessionmaker, CAP)

    shown = pages(client, PUBLIC_PAGES)
    await sign_in_admin(client, sessionmaker)
    shown |= pages(client, SIGNED_IN_PAGES)

    for path, text in shown.items():
        assert BANNER in text, path
    assert UPLOAD_NOTE in shown["/app/upload"]

    ready = client.get("/ready")
    assert ready.status_code == 200
    assert ready.json()["llm_budget"] == "paused"


async def test_yesterdays_spend_does_not_pause_today(
    client: TestClient, sessionmaker: Sessions
) -> None:
    await spend(sessionmaker, CAP * 10, at=datetime.now(UTC) - timedelta(days=1))

    assert BANNER not in client.get("/").text
    assert client.get("/ready").json()["llm_budget"] == "ok"


async def test_uploads_still_work_while_paused(client: TestClient, sessionmaker: Sessions) -> None:
    await spend(sessionmaker, CAP)
    await sign_in_admin(client, sessionmaker)

    response = client.post(
        "/app/upload",
        data={"csrf_token": csrf_of(client)},
        files=[("files", ("a.pdf", make_text_pdf(["INVOICE"]), "application/pdf"))],
        headers=PAGE,
    )

    assert response.status_code == 200
    assert "Queued" in response.text


async def test_without_a_cap_nothing_is_paused(settings: Settings, sessionmaker: Sessions) -> None:
    await spend(sessionmaker, Decimal(1000))

    with make_client(settings, sessionmaker, None) as client:
        assert BANNER not in client.get("/").text
        assert client.get("/ready").json()["llm_budget"] == "ok"
