"""The client address behind a reverse proxy: trusted only from the proxy's address.

The test client connects from the address "testclient", so trusting the proxy means
putting "testclient" in FORWARDED_ALLOW_IPS.
"""

from collections.abc import Iterator
from contextlib import contextmanager

import pytest
from fastapi.testclient import TestClient
from httpx import Response
from sqlalchemy import select

from invoiceflow.db.models import LoginAttempt
from invoiceflow.settings import Settings
from tests.integration.helpers import Sessions
from tests.integration.test_web_auth import PAGE, SAME_SITE, make_client

pytestmark = pytest.mark.anyio

VISITOR = "203.0.113.5"
OTHER_VISITOR = "203.0.113.6"


@contextmanager
def client_behind(
    settings: Settings, sessions: Sessions, trusted: str, **limits: int
) -> Iterator[TestClient]:
    configured = settings.model_copy(update={"forwarded_allow_ips": trusted, **limits})
    with make_client(configured, sessions) as client:
        yield client


def fail_sign_in(client: TestClient, email: str, forwarded_for: str | None) -> Response:
    headers = SAME_SITE | PAGE
    if forwarded_for is not None:
        headers = headers | {"X-Forwarded-For": forwarded_for}
    return client.post(
        "/login", data={"email": email, "password": "not the password!"}, headers=headers
    )


async def recorded_ips(sessions: Sessions) -> list[str]:
    async with sessions() as session:
        return list(await session.scalars(select(LoginAttempt.client_ip).order_by(LoginAttempt.id)))


async def test_behind_a_trusted_proxy_the_forwarded_address_is_counted(
    settings: Settings, sessionmaker: Sessions
) -> None:
    with client_behind(settings, sessionmaker, "testclient") as client:
        fail_sign_in(client, "a@acme.test", VISITOR)

    assert await recorded_ips(sessionmaker) == [VISITOR]


async def test_a_forged_address_before_the_proxys_entry_is_ignored(
    settings: Settings, sessionmaker: Sessions
) -> None:
    """The proxy appends the address it saw; anything to its left came from the client."""
    with client_behind(settings, sessionmaker, "testclient") as client:
        fail_sign_in(client, "a@acme.test", f"198.51.100.1, {VISITOR}")

    assert await recorded_ips(sessionmaker) == [VISITOR]


async def test_the_ip_limit_applies_per_visitor_behind_the_proxy(
    settings: Settings, sessionmaker: Sessions
) -> None:
    with client_behind(settings, sessionmaker, "testclient", login_max_failures_per_ip=2) as client:
        fail_sign_in(client, "a@acme.test", VISITOR)
        fail_sign_in(client, "b@acme.test", VISITOR)

        assert fail_sign_in(client, "c@acme.test", VISITOR).status_code == 429
        # Another visitor behind the same proxy is not blocked by the first one.
        assert fail_sign_in(client, "d@acme.test", OTHER_VISITOR).status_code == 401


async def test_without_a_trusted_proxy_a_forwarded_header_is_ignored(
    settings: Settings, sessionmaker: Sessions
) -> None:
    """The default trusts only 127.0.0.1: a client cannot pick its own address."""
    with client_behind(settings, sessionmaker, "127.0.0.1", login_max_failures_per_ip=2) as client:
        fail_sign_in(client, "a@acme.test", VISITOR)
        fail_sign_in(client, "b@acme.test", OTHER_VISITOR)

        # A fresh forged address does not get around the limit.
        assert fail_sign_in(client, "c@acme.test", "192.0.2.77").status_code == 429

    assert await recorded_ips(sessionmaker) == ["testclient", "testclient"]


def test_the_default_trusts_only_localhost() -> None:
    assert Settings.model_fields["forwarded_allow_ips"].default == "127.0.0.1"
