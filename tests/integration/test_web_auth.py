"""Web sign-in: sessions, cookies, CSRF, the same-origin check and the rate limit."""

from collections.abc import Iterator
from typing import Annotated

import pytest
from fastapi import APIRouter, Depends, Form
from fastapi.testclient import TestClient
from httpx import Response
from sqlalchemy import func, select, update

from invoiceflow.api.app import create_app
from invoiceflow.auth.passwords import WeakPasswordError
from invoiceflow.auth.signin import UnknownUserError, set_password
from invoiceflow.db.models import LoginAttempt, Role, WebSession
from invoiceflow.settings import Settings
from invoiceflow.storage.memory import MemoryStorage
from invoiceflow.web.auth import COOKIE, AdminUser, CurrentUser, require_user
from tests.integration.helpers import Sessions, TestUser, new_user

pytestmark = pytest.mark.anyio

BASE = "https://testserver"
SAME_SITE = {"Origin": BASE}
PAGE = {"Accept": "text/html"}
PASSWORD = "a long enough password"  # noqa: S105  # test users only


async def with_password(sessions: Sessions, user: TestUser, email: str) -> TestUser:
    async with sessions() as session:
        await set_password(session, email, PASSWORD)
        await session.commit()
    return user


@pytest.fixture
async def admin(sessionmaker: Sessions) -> TestUser:
    user = await new_user(sessionmaker, "admin@acme.test")
    return await with_password(sessionmaker, user, "admin@acme.test")


@pytest.fixture
async def viewer(sessionmaker: Sessions, admin: TestUser) -> TestUser:
    user = await new_user(sessionmaker, "viewer@acme.test", Role.VIEWER)
    return await with_password(sessionmaker, user, "viewer@acme.test")


def make_client(settings: Settings, sessions: Sessions) -> TestClient:
    app = create_app(settings, probes=[], storage=MemoryStorage())
    app.state.sessionmaker = sessions
    test_routes = APIRouter()

    @test_routes.get("/app/admin-only")
    async def admin_only(signed_in: AdminUser) -> str:
        return "ok"

    @test_routes.post("/app/echo")
    async def echo(signed_in: CurrentUser, value: Annotated[str, Form()] = "") -> str:
        return value

    @test_routes.post("/app/echo-htmx", dependencies=[Depends(require_user)])
    async def echo_htmx() -> str:
        return "ok"

    app.include_router(test_routes)
    return TestClient(app, base_url=BASE, follow_redirects=False)


@pytest.fixture
def client(settings: Settings, sessionmaker: Sessions) -> Iterator[TestClient]:
    with make_client(settings, sessionmaker) as client:
        yield client


def sign_in(
    client: TestClient, email: str, password: str = PASSWORD, next_page: str = ""
) -> Response:
    return client.post(
        "/login",
        data={"email": email, "password": password, "next": next_page},
        headers=SAME_SITE | PAGE,
    )


def csrf_of(client: TestClient) -> str:
    page = client.get("/app/documents", headers=PAGE)
    marker = 'name="csrf_token" value="'
    start = page.text.index(marker) + len(marker)
    return page.text[start : page.text.index('"', start)]


async def sessions_of(sessions: Sessions) -> int:
    async with sessions() as session:
        return await session.scalar(select(func.count()).select_from(WebSession)) or 0


async def failures(sessions: Sessions) -> int:
    async with sessions() as session:
        return await session.scalar(select(func.count()).select_from(LoginAttempt)) or 0


# Signing in and out -----------------------------------------------------------------------


async def test_sign_in_sets_a_session_cookie_and_opens_the_app(
    client: TestClient, admin: TestUser, sessionmaker: Sessions
) -> None:
    response = sign_in(client, "Admin@Acme.test ")

    assert response.status_code == 303
    assert response.headers["location"] == "/app/documents"
    cookie = response.headers["set-cookie"]
    assert cookie.startswith(f"{COOKIE}=")
    for flag in ("HttpOnly", "Secure", "SameSite=lax", "Path=/", "Max-Age=43200"):
        assert flag in cookie
    assert await sessions_of(sessionmaker) == 1

    page = client.get("/app/documents", headers=PAGE)
    assert page.status_code == 200
    assert "admin@acme.test" in page.text
    assert page.headers["cache-control"] == "no-store"


async def test_the_cookie_is_not_secure_when_turned_off(
    settings: Settings, sessionmaker: Sessions, admin: TestUser
) -> None:
    plain = settings.model_copy(update={"session_cookie_secure": False})
    with make_client(plain, sessionmaker) as client:
        cookie = sign_in(client, "admin@acme.test").headers["set-cookie"]

    assert "Secure" not in cookie


async def test_sign_in_goes_back_to_the_page_asked_for(client: TestClient, admin: TestUser) -> None:
    response = sign_in(client, "admin@acme.test", next_page="/app/review?cursor=x")

    assert response.headers["location"] == "/app/review?cursor=x"


async def test_sign_in_never_sends_to_another_site(client: TestClient, admin: TestUser) -> None:
    response = sign_in(client, "admin@acme.test", next_page="https://evil.example/app")

    assert response.headers["location"] == "/app/documents"


async def test_a_signed_in_user_skips_the_sign_in_page(client: TestClient, admin: TestUser) -> None:
    sign_in(client, "admin@acme.test")

    assert client.get("/login").headers["location"] == "/app/documents"


async def test_sign_out_ends_the_session(
    client: TestClient, admin: TestUser, sessionmaker: Sessions
) -> None:
    sign_in(client, "admin@acme.test")
    token = client.cookies[COOKIE]

    response = client.post("/logout", data={"csrf_token": csrf_of(client)}, headers=PAGE)

    assert response.status_code == 303
    assert response.headers["location"] == "/"
    assert await sessions_of(sessionmaker) == 0
    client.cookies.set(COOKIE, token)  # a copy kept from before does not work either
    assert client.get("/app/documents").status_code == 303


async def test_sign_in_starts_a_new_session_and_ends_the_old_one(
    client: TestClient, admin: TestUser, sessionmaker: Sessions
) -> None:
    sign_in(client, "admin@acme.test")
    first = client.cookies[COOKIE]

    sign_in(client, "admin@acme.test")

    assert client.cookies[COOKIE] != first
    assert await sessions_of(sessionmaker) == 1


# Failed sign-ins --------------------------------------------------------------------------


async def test_a_wrong_password_and_an_unknown_email_look_the_same(
    client: TestClient, admin: TestUser, sessionmaker: Sessions
) -> None:
    wrong_password = sign_in(client, "admin@acme.test", "not the password at all")
    unknown_email = sign_in(client, "nobody@acme.test")

    assert wrong_password.status_code == unknown_email.status_code == 401
    message = "The email or the password is wrong."
    assert message in wrong_password.text
    assert message in unknown_email.text
    assert COOKIE not in client.cookies
    assert await failures(sessionmaker) == 2


async def test_a_user_without_a_password_cannot_sign_in(
    client: TestClient, sessionmaker: Sessions
) -> None:
    await new_user(sessionmaker, "api-only@acme.test")

    assert sign_in(client, "api-only@acme.test").status_code == 401


async def test_too_many_failures_for_an_email_refuse_even_the_right_password(
    settings: Settings, sessionmaker: Sessions, admin: TestUser
) -> None:
    limited = settings.model_copy(update={"login_max_failures_per_email": 3})
    with make_client(limited, sessionmaker) as client:
        for _ in range(3):
            assert sign_in(client, "admin@acme.test", "wrong password!!").status_code == 401

        response = sign_in(client, "admin@acme.test")

    assert response.status_code == 429
    assert "Too many failed sign-ins. Try again in 15 minutes." in response.text
    assert COOKIE not in client.cookies


async def test_too_many_failures_from_one_ip_refuse_other_emails(
    settings: Settings, sessionmaker: Sessions, admin: TestUser, viewer: TestUser
) -> None:
    limited = settings.model_copy(update={"login_max_failures_per_ip": 2})
    with make_client(limited, sessionmaker) as client:
        sign_in(client, "someone@acme.test")
        sign_in(client, "someone-else@acme.test")

        assert sign_in(client, "viewer@acme.test").status_code == 429


async def test_old_failures_do_not_count(
    settings: Settings, sessionmaker: Sessions, admin: TestUser
) -> None:
    limited = settings.model_copy(update={"login_max_failures_per_email": 1})
    with make_client(limited, sessionmaker) as client:
        sign_in(client, "admin@acme.test", "wrong password!!")
        async with sessionmaker() as session:
            await session.execute(
                update(LoginAttempt).values(created_at=func.now() - func.make_interval(0, 0, 0, 1))
            )
            await session.commit()

        assert sign_in(client, "admin@acme.test").status_code == 303


async def test_a_success_clears_the_emails_failures(
    client: TestClient, admin: TestUser, sessionmaker: Sessions
) -> None:
    sign_in(client, "admin@acme.test", "wrong password!!")
    sign_in(client, "admin@acme.test")

    assert await failures(sessionmaker) == 0


# Same origin and CSRF ---------------------------------------------------------------------


@pytest.mark.parametrize(
    "headers",
    [{}, {"Origin": "https://evil.example"}, {"Referer": "https://evil.example/login"}],
)
async def test_sign_in_from_another_site_is_refused(
    client: TestClient, admin: TestUser, headers: dict[str, str]
) -> None:
    response = client.post(
        "/login",
        data={"email": "admin@acme.test", "password": PASSWORD},
        headers=headers | PAGE,
    )

    assert response.status_code == 403
    assert "did not come from this site" in response.text
    assert COOKIE not in client.cookies


async def test_a_same_site_referer_is_enough(client: TestClient, admin: TestUser) -> None:
    response = client.post(
        "/login",
        data={"email": "admin@acme.test", "password": PASSWORD},
        headers={"Referer": f"{BASE}/login"},
    )

    assert response.status_code == 303


async def test_a_form_without_the_csrf_token_is_refused(
    client: TestClient, admin: TestUser
) -> None:
    sign_in(client, "admin@acme.test")

    missing = client.post("/app/echo", data={"value": "x"}, headers=PAGE)
    wrong = client.post("/app/echo", data={"value": "x", "csrf_token": "guess"}, headers=PAGE)

    assert missing.status_code == wrong.status_code == 403
    assert "This form has expired" in missing.text


async def test_a_form_with_the_csrf_token_passes(client: TestClient, admin: TestUser) -> None:
    sign_in(client, "admin@acme.test")

    response = client.post("/app/echo", data={"value": "x", "csrf_token": csrf_of(client)})

    assert response.status_code == 200
    assert response.json() == "x"


async def test_htmx_sends_the_token_in_a_header(client: TestClient, admin: TestUser) -> None:
    sign_in(client, "admin@acme.test")
    token = csrf_of(client)

    page = client.get("/app/documents")
    assert f'hx-headers=\'{{"X-CSRF-Token": "{token}"}}\'' in page.text
    ok = client.post("/app/echo-htmx", headers={"X-CSRF-Token": token, "HX-Request": "true"})
    refused = client.post("/app/echo-htmx", headers={"X-CSRF-Token": "x", "HX-Request": "true"})

    assert ok.status_code == 200
    assert refused.status_code == 403


async def test_logout_needs_the_csrf_token(
    client: TestClient, admin: TestUser, sessionmaker: Sessions
) -> None:
    sign_in(client, "admin@acme.test")

    assert client.post("/logout", headers=PAGE).status_code == 403
    assert await sessions_of(sessionmaker) == 1


# Access -----------------------------------------------------------------------------------


async def test_without_a_session_the_app_sends_to_sign_in(client: TestClient) -> None:
    response = client.get("/app/documents?status=failed")

    assert response.status_code == 303
    assert response.headers["location"] == "/login?next=%2Fapp%2Fdocuments%3Fstatus%3Dfailed"


async def test_htmx_without_a_session_is_told_to_load_sign_in(client: TestClient) -> None:
    response = client.get("/app/documents", headers={"HX-Request": "true"})

    assert response.status_code == 204
    assert response.headers["hx-redirect"] == "/login?next=%2Fapp%2Fdocuments"


async def test_an_expired_session_sends_to_sign_in(
    client: TestClient, admin: TestUser, sessionmaker: Sessions
) -> None:
    sign_in(client, "admin@acme.test")
    async with sessionmaker() as session:
        await session.execute(update(WebSession).values(expires_at=func.now()))
        await session.commit()

    assert client.get("/app/documents").status_code == 303


async def test_a_new_sign_in_removes_expired_sessions(
    client: TestClient, admin: TestUser, viewer: TestUser, sessionmaker: Sessions
) -> None:
    sign_in(client, "viewer@acme.test")
    async with sessionmaker() as session:
        await session.execute(update(WebSession).values(expires_at=func.now()))
        await session.commit()

    sign_in(client, "admin@acme.test")

    assert await sessions_of(sessionmaker) == 1


async def test_admin_pages_refuse_a_viewer(
    client: TestClient, admin: TestUser, viewer: TestUser
) -> None:
    sign_in(client, "viewer@acme.test")
    refused = client.get("/app/admin-only", headers=PAGE)
    sign_in(client, "admin@acme.test")
    allowed = client.get("/app/admin-only", headers=PAGE)

    assert refused.status_code == 403
    assert "This needs the admin role." in refused.text
    assert allowed.status_code == 200


async def test_a_viewer_sees_no_upload_link(
    client: TestClient, admin: TestUser, viewer: TestUser
) -> None:
    sign_in(client, "viewer@acme.test")
    as_viewer = client.get("/app/documents").text
    sign_in(client, "admin@acme.test")
    as_admin = client.get("/app/documents").text

    assert 'href="/app/upload"' not in as_viewer
    assert "read only" in as_viewer
    assert 'href="/app/upload"' in as_admin


async def test_an_api_key_does_not_open_the_web_app(client: TestClient, admin: TestUser) -> None:
    assert client.get("/app/documents", headers=admin.headers).status_code == 303


async def test_a_session_cookie_does_not_open_the_api(client: TestClient, admin: TestUser) -> None:
    sign_in(client, "admin@acme.test")

    assert client.get("/documents").status_code == 401


async def test_a_session_resolves_to_the_users_tenant(
    client: TestClient, admin: TestUser, sessionmaker: Sessions
) -> None:
    sign_in(client, "admin@acme.test")
    async with sessionmaker() as session:
        row = (await session.execute(select(WebSession))).scalar_one()

    assert (row.user_id, row.tenant_id) == (admin.user_id, admin.tenant_id)


# Setting a password -----------------------------------------------------------------------


async def test_set_password_refuses_an_unknown_user_and_a_weak_password(
    sessionmaker: Sessions, admin: TestUser
) -> None:
    async with sessionmaker() as session:
        with pytest.raises(UnknownUserError):
            await set_password(session, "nobody@acme.test", PASSWORD)
        with pytest.raises(WeakPasswordError):
            await set_password(session, "admin@acme.test", "short")
