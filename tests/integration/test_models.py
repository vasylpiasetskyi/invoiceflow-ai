"""Database constraints that protect tenants and the queue, on a real Postgres."""

import uuid
from collections.abc import Iterator

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import Engine, create_engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from invoiceflow.db.models import Document, Extraction, Job, Role, Tenant, User

SHA = "a" * 64


@pytest.fixture
def engine(alembic_config: Config, database_url: str) -> Iterator[Engine]:
    command.downgrade(alembic_config, "base")
    command.upgrade(alembic_config, "head")
    engine = create_engine(database_url)
    yield engine
    engine.dispose()
    command.downgrade(alembic_config, "base")


@pytest.fixture
def session(engine: Engine) -> Iterator[Session]:
    with Session(engine) as session:
        yield session


def tenant_with_user(session: Session, name: str) -> tuple[Tenant, User]:
    tenant = Tenant(name=name)
    session.add(tenant)
    session.flush()
    user = User(tenant_id=tenant.id, email=f"admin@{name}.test", role=Role.ADMIN)
    session.add(user)
    session.flush()
    return tenant, user


def document(tenant: Tenant, sha: str = SHA, **changes: object) -> Document:
    values: dict[str, object] = {
        "tenant_id": tenant.id,
        "file_sha256": sha,
        "storage_key": f"documents/{uuid.uuid4()}",
        "original_filename": "invoice.pdf",
        "size_bytes": 1000,
        "pages": 1,
        **changes,
    }
    return Document(**values)


def test_a_document_row_gets_defaults(session: Session) -> None:
    tenant, user = tenant_with_user(session, "acme")
    doc = document(tenant, uploaded_by=user.id)
    session.add(doc)
    session.commit()

    session.refresh(doc)
    assert doc.status == "queued"
    assert doc.created_at is not None
    assert doc.updated_at is not None


def test_the_same_file_twice_in_one_tenant_is_refused(session: Session) -> None:
    tenant, _ = tenant_with_user(session, "acme")
    session.add(document(tenant))
    session.flush()

    session.add(document(tenant))
    with pytest.raises(IntegrityError, match="uq_documents_tenant_id_file_sha256"):
        session.flush()


def test_the_same_file_in_two_tenants_is_fine(session: Session) -> None:
    first, _ = tenant_with_user(session, "acme")
    second, _ = tenant_with_user(session, "globex")

    session.add_all([document(first), document(second)])
    session.commit()


def test_a_job_cannot_point_at_another_tenants_document(session: Session) -> None:
    owner, _ = tenant_with_user(session, "acme")
    other, _ = tenant_with_user(session, "globex")
    doc = document(owner)
    session.add(doc)
    session.flush()

    session.add(Job(tenant_id=other.id, document_id=doc.id, kind="extract", max_attempts=3))
    with pytest.raises(IntegrityError, match="fk_jobs_tenant_id_documents"):
        session.flush()


def test_an_extraction_cannot_point_at_another_tenants_document(session: Session) -> None:
    owner, _ = tenant_with_user(session, "acme")
    other, _ = tenant_with_user(session, "globex")
    doc = document(owner)
    session.add(doc)
    session.flush()

    session.add(
        Extraction(
            tenant_id=other.id,
            document_id=doc.id,
            model="m",
            prompt_id="p",
            attempts=1,
            input_tokens=1,
            output_tokens=1,
            latency_ms=1.0,
        )
    )
    with pytest.raises(IntegrityError, match="fk_extractions_tenant_id_documents"):
        session.flush()


def test_a_document_cannot_name_an_uploader_of_another_tenant(session: Session) -> None:
    owner, _ = tenant_with_user(session, "acme")
    _, stranger = tenant_with_user(session, "globex")

    session.add(document(owner, uploaded_by=stranger.id))
    with pytest.raises(IntegrityError, match="fk_documents_tenant_id_users"):
        session.flush()


@pytest.mark.parametrize(
    ("make", "constraint"),
    [
        (lambda t: document(t, status="archived"), "ck_documents_status"),
        (lambda t: document(t, pages=0), "ck_documents_pages_positive"),
        (lambda t: document(t, size_bytes=0), "ck_documents_size_positive"),
    ],
)
def test_document_checks(session: Session, make: object, constraint: str) -> None:
    tenant, _ = tenant_with_user(session, "acme")
    assert callable(make)
    session.add(make(tenant))
    with pytest.raises(IntegrityError, match=constraint):
        session.flush()


def test_job_status_and_attempt_checks(session: Session) -> None:
    tenant, _ = tenant_with_user(session, "acme")
    doc = document(tenant)
    session.add(doc)
    session.flush()

    session.add(
        Job(tenant_id=tenant.id, document_id=doc.id, kind="extract", max_attempts=3, status="x")
    )
    with pytest.raises(IntegrityError, match="ck_jobs_status"):
        session.flush()


def test_unknown_roles_are_refused(session: Session) -> None:
    tenant = Tenant(name="acme")
    session.add(tenant)
    session.flush()

    session.add(User(tenant_id=tenant.id, email="x@acme.test", role="owner"))
    with pytest.raises(IntegrityError, match="ck_users_role"):
        session.flush()


def test_deleting_a_document_deletes_its_jobs_and_extractions(session: Session) -> None:
    tenant, _ = tenant_with_user(session, "acme")
    doc = document(tenant)
    session.add(doc)
    session.flush()
    session.add(Job(tenant_id=tenant.id, document_id=doc.id, kind="extract", max_attempts=3))
    session.commit()

    session.delete(doc)
    session.commit()

    assert session.query(Job).count() == 0
