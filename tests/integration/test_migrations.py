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
    assert current_revision(sync_engine) == head == "0004"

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
    }
