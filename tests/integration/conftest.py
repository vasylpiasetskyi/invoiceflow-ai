"""Integration tests run against a real Postgres 16 in Docker.

By default, pytest starts a throwaway Postgres container (testcontainers) for the test
session and removes it afterwards; Docker must be running. To use a database you already
run instead (faster repeated runs, or CI), set TEST_DATABASE_URL, for example:
    export TEST_DATABASE_URL=postgresql+psycopg://test:test@127.0.0.1:55432/invoiceflow_test

The database is wiped by the tests: never point TEST_DATABASE_URL at real data.
"""

import os
from collections.abc import AsyncIterator, Iterator
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from docker.errors import DockerException
from pydantic import SecretStr
from sqlalchemy import create_engine, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from testcontainers.community.postgres import PostgresContainer

from invoiceflow.db.session import create_engine as create_async_db_engine
from invoiceflow.db.session import create_sessionmaker
from invoiceflow.settings import DatabaseSettings

ROOT = Path(__file__).resolve().parents[2]
POSTGRES_IMAGE = "postgres:16-alpine"  # same major version as docker-compose.yml


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    """Everything in tests/integration/ gets the `integration` marker."""
    here = Path(__file__).parent
    for item in items:
        if here in item.path.parents:
            item.add_marker(pytest.mark.integration)


@pytest.fixture(scope="session")
def database_url() -> Iterator[str]:
    url = os.environ.get("TEST_DATABASE_URL")
    if url:
        yield url
        return

    try:
        container = PostgresContainer(POSTGRES_IMAGE, driver="psycopg")
        container.start()
    except DockerException as exc:
        if os.environ.get("CI"):
            raise
        pytest.skip(f"Docker is not available to start Postgres ({type(exc).__name__})")
    try:
        yield container.get_connection_url()
    finally:
        container.stop()


@pytest.fixture
def alembic_config(database_url: str) -> Config:
    config = Config(ROOT / "alembic.ini")
    config.attributes["database_url"] = database_url
    config.attributes["configure_logger"] = False  # keep pytest's log capture
    return config


TABLES = ("jobs", "extractions", "documents", "api_keys", "users", "tenants")


@pytest.fixture
def migrated(alembic_config: Config, database_url: str) -> Iterator[str]:
    """A database at the head migration, emptied after the test. Yields its URL."""
    command.upgrade(alembic_config, "head")
    yield database_url
    engine = create_engine(database_url)
    try:
        with engine.begin() as conn:
            conn.execute(text(f"TRUNCATE {', '.join(TABLES)} CASCADE"))
    finally:
        engine.dispose()


@pytest.fixture
async def sessionmaker(migrated: str) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = create_async_db_engine(DatabaseSettings(database_url=SecretStr(migrated)))
    yield create_sessionmaker(engine)
    await engine.dispose()
