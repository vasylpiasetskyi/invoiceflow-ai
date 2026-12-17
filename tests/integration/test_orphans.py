"""cleanup-orphans: stored files without a document row are deleted after a grace period."""

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import create_engine, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from invoiceflow.auth.users import create_user
from invoiceflow.cli import main
from invoiceflow.db.models import Document, Role
from invoiceflow.documents.orphans import cleanup_orphans
from invoiceflow.documents.upload import UploadLimits, upload_document
from invoiceflow.settings import StorageSettings
from invoiceflow.storage.base import new_document_key
from invoiceflow.storage.ensure_bucket import ensure_bucket
from invoiceflow.storage.memory import MemoryStorage
from invoiceflow.storage.s3 import create_s3_client
from tests.pdfs import make_pdf

Sessions = async_sessionmaker[AsyncSession]

PDF = "application/pdf"
LIMITS = UploadLimits(max_bytes=100_000, max_pages=10, job_max_attempts=3)
START = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)


class Clock:
    def __init__(self) -> None:
        self.now = START

    def __call__(self) -> datetime:
        return self.now


async def new_tenant(sessions: Sessions, name: str) -> tuple[uuid.UUID, uuid.UUID]:
    async with sessions() as session:
        user, _ = await create_user(
            session, email=f"admin@{name}.test", role=Role.ADMIN, tenant_name=name
        )
        await session.commit()
    return user.tenant_id, user.id


async def upload(
    sessions: Sessions, storage: MemoryStorage, tenant_id: uuid.UUID, user_id: uuid.UUID
) -> str:
    async with sessions() as session:
        result = await upload_document(
            session,
            storage,
            tenant_id=tenant_id,
            user_id=user_id,
            data=make_pdf(title=str(uuid.uuid4())),
            filename="a.pdf",
            limits=LIMITS,
        )
    return result.document.storage_key


@pytest.mark.anyio
async def test_only_old_files_without_a_row_are_deleted(sessionmaker: Sessions) -> None:
    clock = Clock()
    storage = MemoryStorage(now=clock)
    acme, acme_user = await new_tenant(sessionmaker, "acme")
    globex, globex_user = await new_tenant(sessionmaker, "globex")

    # Two hours ago: one real upload per tenant, and one orphan per tenant.
    acme_doc = await upload(sessionmaker, storage, acme, acme_user)
    globex_doc = await upload(sessionmaker, storage, globex, globex_user)
    acme_old_orphan = new_document_key(acme)
    globex_old_orphan = new_document_key(globex)
    await storage.put(acme_old_orphan, b"%PDF-", content_type=PDF)
    await storage.put(globex_old_orphan, b"%PDF-", content_type=PDF)
    # Ten minutes ago: an orphan that may be an upload still in progress.
    clock.now = START + timedelta(minutes=110)
    acme_recent_orphan = new_document_key(acme)
    await storage.put(acme_recent_orphan, b"%PDF-", content_type=PDF)
    clock.now = START + timedelta(hours=2)

    report = await cleanup_orphans(sessionmaker, storage, grace=timedelta(hours=1), now=clock)

    assert report.checked == 5
    assert sorted(report.orphans) == sorted([acme_old_orphan, globex_old_orphan])
    left = {obj.key for obj in await storage.list_objects("")}
    assert left == {acme_doc, globex_doc, acme_recent_orphan}


@pytest.mark.anyio
async def test_a_dry_run_lists_orphans_but_deletes_nothing(sessionmaker: Sessions) -> None:
    clock = Clock()
    storage = MemoryStorage(now=clock)
    acme, _ = await new_tenant(sessionmaker, "acme")
    orphan = new_document_key(acme)
    await storage.put(orphan, b"%PDF-", content_type=PDF)
    clock.now = START + timedelta(days=1)

    report = await cleanup_orphans(sessionmaker, storage, dry_run=True, now=clock)

    assert report.orphans == [orphan]
    assert [obj.key for obj in await storage.list_objects("")] == [orphan]


@pytest.mark.anyio
async def test_files_of_documents_are_never_deleted(sessionmaker: Sessions) -> None:
    clock = Clock()
    storage = MemoryStorage(now=clock)
    acme, user = await new_tenant(sessionmaker, "acme")
    key = await upload(sessionmaker, storage, acme, user)
    clock.now = START + timedelta(days=30)

    report = await cleanup_orphans(sessionmaker, storage, now=clock)

    assert report.orphans == []
    assert await storage.get(key)
    async with sessionmaker() as session:
        assert await session.scalar(select(Document.storage_key)) == key


def test_the_cli_checks_s3_and_keeps_files_in_the_grace_period(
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
    assert (
        main(["create-user", "--email", "a@acme.test", "--role", "admin", "--tenant", "acme"]) == 0
    )
    engine = create_engine(migrated)
    try:
        with engine.connect() as conn:
            acme = conn.execute(text("SELECT id FROM tenants WHERE name = 'acme'")).scalar_one()
    finally:
        engine.dispose()
    client = create_s3_client(settings)
    try:
        ensure_bucket(client, settings.s3_bucket, settings.s3_region)
        client.put_object(Bucket=settings.s3_bucket, Key=new_document_key(acme), Body=b"%PDF-")
    finally:
        client.close()
    capsys.readouterr()

    assert main(["cleanup-orphans"]) == 0
    assert capsys.readouterr().out == "checked 1 objects; deleted 0 orphans\n"
    with pytest.raises(SystemExit):
        main(["cleanup-orphans", "--older-than-minutes", "0"])
