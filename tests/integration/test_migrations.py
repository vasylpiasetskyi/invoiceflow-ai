"""Migrations run on a real Postgres, both ways, and match the ORM models."""

from collections.abc import Iterator

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import Engine, create_engine, inspect, text

from invoiceflow.db import models  # noqa: F401  # registers the tables
from invoiceflow.db.base import Base


@pytest.fixture
def sync_engine(database_url: str) -> Iterator[Engine]:
    engine = create_engine(database_url)
    yield engine
    engine.dispose()


@pytest.fixture(autouse=True)
def clean_database(alembic_config: Config) -> Iterator[None]:
    command.downgrade(alembic_config, "base")
    yield
    command.downgrade(alembic_config, "base")


def current_revision(engine: Engine) -> str | None:
    with engine.connect() as conn:
        return MigrationContext.configure(conn).get_current_revision()


def test_upgrade_to_head_then_downgrade_to_base(
    alembic_config: Config, sync_engine: Engine
) -> None:
    head = ScriptDirectory.from_config(alembic_config).get_current_head()

    command.upgrade(alembic_config, "head")
    assert current_revision(sync_engine) == head == "0008"

    command.downgrade(alembic_config, "base")
    assert current_revision(sync_engine) is None


def test_migrations_match_the_models(alembic_config: Config, sync_engine: Engine) -> None:
    """A model change without a migration (or the reverse) fails here, not in production."""
    command.upgrade(alembic_config, "head")

    with sync_engine.connect() as conn:
        diff = compare_metadata(MigrationContext.configure(conn), Base.metadata)

    assert diff == []


def test_first_migration_creates_no_tables(alembic_config: Config, sync_engine: Engine) -> None:
    command.upgrade(alembic_config, "0001")

    tables = set(inspect(sync_engine).get_table_names())
    assert tables == {"alembic_version"}
    with sync_engine.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM alembic_version")).scalar_one() == 1


def test_head_creates_every_table(alembic_config: Config, sync_engine: Engine) -> None:
    command.upgrade(alembic_config, "head")

    tables = set(inspect(sync_engine).get_table_names())
    assert tables == {
        "alembic_version",
        "tenants",
        "users",
        "api_keys",
        "documents",
        "extractions",
        "jobs",
        "suppliers",
        "purchase_orders",
        "purchase_order_lines",
        "audit_events",
        "corrections",
        "web_sessions",
        "login_attempts",
        "llm_calls",
    }


def test_extracted_documents_move_to_review_with_a_reason_and_back(
    alembic_config: Config, sync_engine: Engine
) -> None:
    """0005: nothing processed before routing existed is approved without a person."""
    command.upgrade(alembic_config, "0004")
    with sync_engine.begin() as conn:
        tenant = conn.execute(
            text("INSERT INTO tenants (id, name) VALUES (gen_random_uuid(), 't') RETURNING id")
        ).scalar_one()
        documents = {}
        for status in ("extracted", "failed"):
            documents[status] = conn.execute(
                text(
                    "INSERT INTO documents (id, tenant_id, status, file_sha256, storage_key, "
                    "original_filename, size_bytes, pages) VALUES (gen_random_uuid(), :t, "
                    ":s, :s, :s, 'a.pdf', 1, 1) RETURNING id"
                ),
                {"t": tenant, "s": status},
            ).scalar_one()
        for minute in (0, 1):  # two runs of the extracted document; the latest is routed
            conn.execute(
                text(
                    "INSERT INTO extractions (id, tenant_id, document_id, invoice, problems, "
                    "model, prompt_id, attempts, input_tokens, output_tokens, latency_ms, "
                    "created_at) VALUES (gen_random_uuid(), :t, :d, '{}', '[]', 'm', 'p', 1, "
                    "0, 0, 0, now() + make_interval(mins => :m))"
                ),
                {"t": tenant, "d": documents["extracted"], "m": minute},
            )

    command.upgrade(alembic_config, "0005")

    with sync_engine.connect() as conn:
        statuses = dict(conn.execute(text("SELECT id, status FROM documents")).all())
        assert statuses == {
            documents["extracted"]: "needs_review",
            documents["failed"]: "failed",
        }
        routings = conn.execute(
            text("SELECT routing FROM extractions ORDER BY created_at")
        ).scalars()
        older, newer = list(routings)
        assert older is None
        assert newer["reasons"][0]["code"] == "not_routed"
        assert conn.execute(
            text("SELECT document_id, action, status_before, status_after FROM audit_events")
        ).all() == [(documents["extracted"], "routed", "extracted", "needs_review")]

    command.downgrade(alembic_config, "0004")

    with sync_engine.connect() as conn:
        statuses = dict(conn.execute(text("SELECT id, status FROM documents")).all())
        assert statuses[documents["extracted"]] == "extracted"
