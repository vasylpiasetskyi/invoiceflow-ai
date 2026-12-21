"""Users, API keys and Bearer auth against a real Postgres."""

import asyncio
import io
from collections.abc import Iterator
from typing import Annotated

import pytest
from fastapi import Depends
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from invoiceflow.api.app import create_app
from invoiceflow.api.auth import require_admin
from invoiceflow.auth.keys import NewKey
from invoiceflow.auth.passwords import verify_password
from invoiceflow.auth.users import Principal, UserExistsError, authenticate, create_user
from invoiceflow.cli import main
from invoiceflow.db.models import ApiKey, Role, Tenant, User
from invoiceflow.db.session import create_engine, create_sessionmaker
from invoiceflow.settings import DatabaseSettings, Settings

Sessions = async_sessionmaker[AsyncSession]


async def new_user(
    sessions: Sessions, email: str, role: Role = Role.ADMIN, tenant: str = "acme"
) -> NewKey:
    async with sessions() as session:
        _, key = await create_user(session, email=email, role=role, tenant_name=tenant)
        await session.commit()
    return key


@pytest.mark.anyio
async def test_create_user_makes_the_tenant_once(sessionmaker: Sessions) -> None:
    await new_user(sessionmaker, "a@acme.test")
    await new_user(sessionmaker, "b@acme.test", Role.VIEWER)
    await new_user(sessionmaker, "c@globex.test", tenant="globex")

    async with sessionmaker() as session:
        tenants = (await session.scalars(select(Tenant.name).order_by(Tenant.name))).all()
        users = (await session.scalars(select(User.email).order_by(User.email))).all()
        keys = (await session.scalars(select(ApiKey.key_hash))).all()
    assert tenants == ["acme", "globex"]
    assert users == ["a@acme.test", "b@acme.test", "c@globex.test"]
    assert len(set(keys)) == 3


@pytest.mark.anyio
async def test_an_email_is_used_once_whatever_its_case(sessionmaker: Sessions) -> None:
    await new_user(sessionmaker, "a@acme.test")

    with pytest.raises(UserExistsError):
        await new_user(sessionmaker, "A@ACME.test", tenant="globex")


@pytest.mark.anyio
async def test_a_key_resolves_to_its_user_and_tenant(sessionmaker: Sessions) -> None:
    key = await new_user(sessionmaker, "viewer@acme.test", Role.VIEWER)

    async with sessionmaker() as session:
        principal = await authenticate(session, key.key)

    assert principal is not None
    assert (principal.email, principal.role, principal.tenant_name) == (
        "viewer@acme.test",
        Role.VIEWER,
        "acme",
    )
    assert not principal.is_admin


@pytest.mark.anyio
@pytest.mark.parametrize("make_bad", [lambda k: k + "x", lambda k: k[4:], lambda k: ""])
async def test_unknown_keys_resolve_to_nobody(sessionmaker: Sessions, make_bad: object) -> None:
    key = await new_user(sessionmaker, "a@acme.test")
    assert callable(make_bad)

    async with sessionmaker() as session:
        assert await authenticate(session, make_bad(key.key)) is None


@pytest.mark.anyio
async def test_a_revoked_key_resolves_to_nobody(sessionmaker: Sessions) -> None:
    key = await new_user(sessionmaker, "a@acme.test")
    async with sessionmaker() as session:
        await session.execute(update(ApiKey).values(revoked_at=ApiKey.created_at))
        await session.commit()

        assert await authenticate(session, key.key) is None


# API -------------------------------------------------------------------------------------


@pytest.fixture
def client(settings: Settings, sessionmaker: Sessions) -> Iterator[TestClient]:
    app = create_app(settings, probes=[])
    app.state.sessionmaker = sessionmaker

    @app.post("/admin-only")
    async def admin_only(principal: Annotated[Principal, Depends(require_admin)]) -> str:
        return principal.email

    with TestClient(app) as test_client:
        yield test_client


def bearer(key: NewKey) -> dict[str, str]:
    return {"Authorization": f"Bearer {key.key}"}


@pytest.mark.anyio
async def test_me_shows_the_caller(client: TestClient, sessionmaker: Sessions) -> None:
    key = await new_user(sessionmaker, "a@acme.test")

    response = client.get("/me", headers=bearer(key))

    assert response.status_code == 200
    body = response.json()
    assert (body["email"], body["role"], body["tenant"]["name"]) == ("a@acme.test", "admin", "acme")


@pytest.mark.anyio
@pytest.mark.parametrize(
    "headers",
    [{}, {"Authorization": "Bearer ifk_unknown"}, {"Authorization": "Basic dXNlcjpwYXNz"}],
)
async def test_missing_or_bad_keys_get_401_without_details(
    client: TestClient, headers: dict[str, str]
) -> None:
    response = client.get("/me", headers=headers)

    assert response.status_code == 401
    assert response.json() == {"detail": "missing or invalid API key"}
    assert response.headers["WWW-Authenticate"] == "Bearer"


@pytest.mark.anyio
async def test_viewers_cannot_use_admin_actions(client: TestClient, sessionmaker: Sessions) -> None:
    admin = await new_user(sessionmaker, "admin@acme.test")
    viewer = await new_user(sessionmaker, "viewer@acme.test", Role.VIEWER)

    assert client.post("/admin-only", headers=bearer(admin)).status_code == 200
    response = client.post("/admin-only", headers=bearer(viewer))
    assert response.status_code == 403
    assert response.json() == {"detail": "this action needs the admin role"}


@pytest.mark.anyio
async def test_using_a_key_records_when(client: TestClient, sessionmaker: Sessions) -> None:
    key = await new_user(sessionmaker, "a@acme.test")

    client.get("/me", headers=bearer(key))

    async with sessionmaker() as session:
        assert await session.scalar(select(ApiKey.last_used_at)) is not None


# CLI -------------------------------------------------------------------------------------


def test_cli_creates_a_user_and_prints_a_working_key(
    migrated: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Synchronous: the CLI runs its own event loop, like the real command."""
    monkeypatch.setenv("DATABASE_URL", migrated)
    args = ["create-user", "--email", "Admin@Demo.test", "--role", "admin", "--tenant", "demo"]

    assert main(args) == 0

    out = capsys.readouterr().out
    assert "created admin admin@demo.test in tenant demo" in out
    key = out.strip().splitlines()[-1]

    async def resolve() -> Principal | None:
        engine = create_engine(DatabaseSettings(database_url=SecretStr(migrated)))
        try:
            async with create_sessionmaker(engine)() as session:
                return await authenticate(session, key)
        finally:
            await engine.dispose()

    principal = asyncio.run(resolve())
    assert principal is not None
    assert principal.tenant_name == "demo"

    assert main(args) == 1
    assert "already exists" in capsys.readouterr().err


ADMIN_PASSWORD = "a long enough password"  # noqa: S105  # test users only


def _users_in(database_url: str) -> list[tuple[str, Role, str, str | None]]:
    async def read() -> list[tuple[str, Role, str, str | None]]:
        engine = create_engine(DatabaseSettings(database_url=SecretStr(database_url)))
        try:
            async with create_sessionmaker(engine)() as session:
                rows = await session.execute(
                    select(User.email, User.role, Tenant.name, User.password_hash).join(
                        Tenant, Tenant.id == User.tenant_id
                    )
                )
                return [tuple(row) for row in rows]  # type: ignore[misc]
        finally:
            await engine.dispose()

    return asyncio.run(read())


def test_create_admin_makes_an_admin_who_can_sign_in_and_use_the_api(
    migrated: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("DATABASE_URL", migrated)
    monkeypatch.setattr("sys.stdin", io.StringIO(ADMIN_PASSWORD + "\n"))

    assert main(["create-admin", "--email", "Me@Example.test", "--stdin"]) == 0

    out = capsys.readouterr().out
    assert "created admin me@example.test in tenant workspace" in out
    assert "/login" in out
    key = out.strip().splitlines()[-1]

    [(email, role, tenant, password_hash)] = _users_in(migrated)
    assert (email, role, tenant) == ("me@example.test", Role.ADMIN, "workspace")
    assert verify_password(password_hash, ADMIN_PASSWORD)

    async def resolve() -> Principal | None:
        engine = create_engine(DatabaseSettings(database_url=SecretStr(migrated)))
        try:
            async with create_sessionmaker(engine)() as session:
                return await authenticate(session, key)
        finally:
            await engine.dispose()

    principal = asyncio.run(resolve())
    assert principal is not None
    assert principal.tenant_name == "workspace"


def test_create_admin_takes_a_tenant(
    migrated: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("DATABASE_URL", migrated)
    monkeypatch.setattr("sys.stdin", io.StringIO(ADMIN_PASSWORD + "\n"))

    assert main(["create-admin", "--email", "me@acme.test", "--tenant", "acme", "--stdin"]) == 0

    assert [(email, tenant) for email, _, tenant, _ in _users_in(migrated)] == [
        ("me@acme.test", "acme")
    ]


def test_create_admin_asks_twice_and_refuses_a_mismatch(
    migrated: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("DATABASE_URL", migrated)
    answers = iter([ADMIN_PASSWORD, ADMIN_PASSWORD + "!"])
    monkeypatch.setattr("getpass.getpass", lambda prompt="": next(answers))

    assert main(["create-admin", "--email", "me@example.test"]) == 1

    assert "do not match" in capsys.readouterr().err
    assert _users_in(migrated) == []


def test_create_admin_refuses_a_weak_password_and_creates_nothing(
    migrated: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("DATABASE_URL", migrated)
    monkeypatch.setattr("sys.stdin", io.StringIO("short\n"))

    assert main(["create-admin", "--email", "me@example.test", "--stdin"]) == 1

    assert "at least 12 characters" in capsys.readouterr().err
    assert _users_in(migrated) == []


def test_create_admin_refuses_an_existing_email_and_keeps_its_password(
    migrated: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("DATABASE_URL", migrated)
    monkeypatch.setattr("sys.stdin", io.StringIO(ADMIN_PASSWORD + "\n"))
    assert main(["create-admin", "--email", "me@example.test", "--stdin"]) == 0
    capsys.readouterr()

    monkeypatch.setattr("sys.stdin", io.StringIO("another long password\n"))
    assert main(["create-admin", "--email", "ME@example.test", "--stdin"]) == 1

    assert "already exists" in capsys.readouterr().err
    [(_, _, _, password_hash)] = _users_in(migrated)
    assert verify_password(password_hash, ADMIN_PASSWORD)
