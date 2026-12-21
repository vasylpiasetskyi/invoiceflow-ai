"""Sandbox cleanup: an expired sandbox loses its files and every row; nothing else does."""

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import create_engine, func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from invoiceflow.auth.sessions import start_session
from invoiceflow.checks import CheckSettings
from invoiceflow.cli import main
from invoiceflow.db.models import LlmCall, Tenant, User
from invoiceflow.demo.sandbox import TENANT_TABLES, delete_expired_sandboxes
from invoiceflow.documents.review import correct_document
from invoiceflow.extraction.schema import Invoice
from invoiceflow.settings import StorageSettings
from invoiceflow.storage.base import new_document_key, tenant_documents_prefix
from invoiceflow.storage.ensure_bucket import ensure_bucket
from invoiceflow.storage.memory import MemoryStorage
from invoiceflow.storage.s3 import create_s3_client
from invoiceflow.worker.housekeeping import sandbox_cleanup
from tests.integration.flow import TODAY, load_vendor_master, process
from tests.integration.helpers import Sessions, TestUser, new_user, queue_document

pytestmark = pytest.mark.anyio

NOW = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)


async def sandbox_user(sessions: Sessions, name: str, expires_at: datetime) -> TestUser:
    user = await new_user(sessions, f"visitor@{name}.invalid", tenant=name)
    async with sessions() as session:
        await session.execute(
            update(Tenant)
            .where(Tenant.id == user.tenant_id)
            .values(expires_at=expires_at, created_from_ip="203.0.113.5")
        )
        await session.commit()
    return user


async def fill(sessions: Sessions, storage: MemoryStorage, user: TestUser) -> None:
    """Rows in every tenant table: master data, a processed and corrected document with
    its job, extractions and audit events, a web session (the API key comes with the
    user)."""
    await load_vendor_master(sessions, user)
    document_id = await process(sessions, storage, user, title=f"doc-{uuid.uuid4().hex[:6]}")
    async with sessions() as session:
        await correct_document(
            session,
            tenant_id=user.tenant_id,
            document_id=document_id,
            actor_id=user.user_id,
            changes=Invoice(total=Decimal("500.00")),
            settings=CheckSettings(),
            today=TODAY,
        )
        db_user = await session.get_one(User, user.user_id)
        tenant = await session.get_one(Tenant, user.tenant_id)
        await start_session(session, db_user, tenant.name, max_age=timedelta(hours=1))
        await session.commit()


async def rows(sessions: Sessions, tenant_id: uuid.UUID) -> dict[str, int]:
    async with sessions() as session:
        return {
            table.__tablename__: await _count(session, table, tenant_id) for table in TENANT_TABLES
        } | {
            "llm_calls": await _count(session, LlmCall, tenant_id),
            "tenants": await session.scalar(
                select(func.count()).select_from(Tenant).where(Tenant.id == tenant_id)
            )
            or 0,
        }


async def _count(session: AsyncSession, table: Any, tenant_id: uuid.UUID) -> int:
    column = table.__table__.c.tenant_id
    return await session.scalar(select(func.count()).where(column == tenant_id)) or 0


async def files(storage: MemoryStorage, tenant_id: uuid.UUID) -> int:
    return len(await storage.list_objects(tenant_documents_prefix(tenant_id)))


async def test_an_expired_sandbox_loses_its_files_and_every_row(
    sessionmaker: Sessions,
) -> None:
    storage = MemoryStorage()
    expired = await sandbox_user(sessionmaker, "sandbox-old", NOW - timedelta(minutes=1))
    await fill(sessionmaker, storage, expired)
    before = await rows(sessionmaker, expired.tenant_id)
    # The test means something only if every table had rows to delete.
    assert all(before.values()), before
    assert await files(storage, expired.tenant_id) == 1

    deleted = await delete_expired_sandboxes(sessionmaker, storage, now=NOW)

    assert deleted == ["sandbox-old"]
    after = await rows(sessionmaker, expired.tenant_id)
    assert after == {name: 0 for name in before} | {"llm_calls": before["llm_calls"]}
    assert await files(storage, expired.tenant_id) == 0


async def test_unexpired_sandboxes_the_demo_and_normal_tenants_are_untouched(
    sessionmaker: Sessions,
) -> None:
    storage = MemoryStorage()
    kept = [
        await sandbox_user(sessionmaker, "sandbox-new", NOW + timedelta(minutes=1)),
        await new_user(sessionmaker, "seed@demo.invalid", tenant="demo"),
        await new_user(sessionmaker, "admin@acme.test", tenant="acme"),
    ]
    for user in kept:
        await fill(sessionmaker, storage, user)
    expired = await sandbox_user(sessionmaker, "sandbox-old", NOW - timedelta(hours=2))
    await queue_document(sessionmaker, storage, expired)
    before = [
        (await rows(sessionmaker, u.tenant_id), await files(storage, u.tenant_id)) for u in kept
    ]

    assert await sandbox_cleanup(sessionmaker, storage, now=lambda: NOW)() == ["sandbox-old"]

    after = [
        (await rows(sessionmaker, u.tenant_id), await files(storage, u.tenant_id)) for u in kept
    ]
    assert after == before
    assert await files(storage, expired.tenant_id) == 0


async def test_a_second_run_finds_nothing(sessionmaker: Sessions) -> None:
    storage = MemoryStorage()
    expired = await sandbox_user(sessionmaker, "sandbox-old", NOW - timedelta(minutes=1))
    await queue_document(sessionmaker, storage, expired)

    assert await delete_expired_sandboxes(sessionmaker, storage, now=NOW) == ["sandbox-old"]
    assert await delete_expired_sandboxes(sessionmaker, storage, now=NOW) == []


async def test_a_run_that_stopped_after_the_files_is_finished_next_time(
    sessionmaker: Sessions,
) -> None:
    storage = MemoryStorage()
    expired = await sandbox_user(sessionmaker, "sandbox-old", NOW - timedelta(minutes=1))
    await queue_document(sessionmaker, storage, expired)
    # As if the last run died between the files and the rows: the files are gone.
    for stored in await storage.list_objects(tenant_documents_prefix(expired.tenant_id)):
        await storage.delete(stored.key)

    assert await delete_expired_sandboxes(sessionmaker, storage, now=NOW) == ["sandbox-old"]
    assert (await rows(sessionmaker, expired.tenant_id))["tenants"] == 0


def test_the_cli_deletes_expired_sandboxes_in_s3(
    migrated: str,
    minio_settings: StorageSettings,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Synchronous: the CLI runs its own event loop.
    settings = minio_settings.model_copy(update={"s3_bucket": f"test-{uuid.uuid4().hex[:12]}"})
    assert settings.s3_endpoint_url is not None
    env = {
        "DATABASE_URL": migrated,
        "S3_ENDPOINT_URL": settings.s3_endpoint_url,
        "S3_PUBLIC_ENDPOINT_URL": settings.s3_endpoint_url,
        "S3_BUCKET": settings.s3_bucket,
        "S3_ACCESS_KEY": settings.s3_access_key.get_secret_value(),
        "S3_SECRET_KEY": settings.s3_secret_key.get_secret_value(),
        "S3_REGION": settings.s3_region,
    }
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    for name in ("sandbox-old", "sandbox-new"):
        assert (
            main(
                ["create-user", "--email", f"v@{name}.invalid", "--role", "admin", "--tenant", name]
            )
            == 0
        )
    engine = create_engine(migrated)
    try:
        with engine.begin() as conn:
            conn.execute(
                text(
                    "UPDATE tenants SET expires_at = now() + CASE name"
                    " WHEN 'sandbox-old' THEN interval '-1 minute'"
                    " ELSE interval '1 hour' END WHERE name LIKE 'sandbox-%'"
                )
            )
            ids = {row.name: row.id for row in conn.execute(text("SELECT name, id FROM tenants"))}
    finally:
        engine.dispose()
    client = create_s3_client(settings)
    try:
        ensure_bucket(client, settings.s3_bucket, settings.s3_region)
        keys = {name: new_document_key(ids[name]) for name in ("sandbox-old", "sandbox-new")}
        for key in keys.values():
            client.put_object(Bucket=settings.s3_bucket, Key=key, Body=b"%PDF-")
        capsys.readouterr()

        assert main(["cleanup-sandboxes"]) == 0

        assert capsys.readouterr().out == "deleted sandbox-old\ndeleted 1 expired sandboxes\n"
        listed = client.list_objects_v2(Bucket=settings.s3_bucket).get("Contents", [])
        assert [item["Key"] for item in listed] == [keys["sandbox-new"]]
    finally:
        client.close()
