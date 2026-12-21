"""Integration tests run against a real Postgres 16 and MinIO in Docker.

By default, pytest starts a throwaway Postgres container (testcontainers) for the test
session and removes it afterwards; Docker must be running. To use a database you already
run instead (faster repeated runs, or CI), set TEST_DATABASE_URL, for example:
    export TEST_DATABASE_URL=postgresql+psycopg://test:test@127.0.0.1:55432/invoiceflow_test

The database is wiped by the tests: never point TEST_DATABASE_URL at real data.

MinIO always runs in a throwaway container, from the image pinned in docker-compose.yml.
"""

import os
import re
from collections.abc import AsyncIterator, Callable, Iterator
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from docker.errors import DockerException
from pydantic import SecretStr
from sqlalchemy import create_engine, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from testcontainers.community.postgres import PostgresContainer
from testcontainers.core.container import DockerContainer
from testcontainers.core.wait_strategies import HttpWaitStrategy

from invoiceflow.db.session import create_engine as create_async_db_engine
from invoiceflow.db.session import create_sessionmaker
from invoiceflow.settings import DatabaseSettings, StorageSettings

ROOT = Path(__file__).resolve().parents[2]
POSTGRES_IMAGE = "postgres:16-alpine"  # same major version as docker-compose.yml
MINIO_ACCESS_KEY = "test-access"
MINIO_SECRET_KEY = "test-secret-key"  # noqa: S105  # throwaway test container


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

    container = _start_or_skip(
        lambda: PostgresContainer(POSTGRES_IMAGE, driver="psycopg"), "Postgres"
    )
    try:
        yield container.get_connection_url()
    finally:
        container.stop()


def _start_or_skip[C: DockerContainer](make: Callable[[], C], what: str) -> C:
    """Build and start a container; skip the test locally if Docker is missing."""
    try:
        container = make()
        container.start()
    except DockerException as exc:
        if os.environ.get("CI"):
            raise
        pytest.skip(f"Docker is not available to start {what} ({type(exc).__name__})")
    return container


def compose_minio_image() -> str:
    """The MinIO image docker-compose.yml pins, so tests run the same server as dev."""
    compose = (ROOT / "docker-compose.yml").read_text()
    match = re.search(r"^\s*image:\s*(\S*/minio@sha256:[0-9a-f]{64})\s*$", compose, re.MULTILINE)
    if match is None:
        raise RuntimeError("no pinned MinIO image found in docker-compose.yml")
    return match.group(1)


@pytest.fixture(scope="session")
def minio_settings() -> Iterator[StorageSettings]:
    """A throwaway MinIO server. Tests create their own buckets; `s3_bucket` is unused."""
    image = compose_minio_image()
    container = _start_or_skip(
        lambda: (
            DockerContainer(image)
            .with_command(["server", "/data"])
            .with_envs(MINIO_ROOT_USER=MINIO_ACCESS_KEY, MINIO_ROOT_PASSWORD=MINIO_SECRET_KEY)
            .with_exposed_ports(9000)
            .waiting_for(HttpWaitStrategy(9000, "/minio/health/live"))
        ),
        "MinIO",
    )
    try:
        host = container.get_container_host_ip()
        port = container.get_exposed_port(9000)
        yield StorageSettings(
            s3_endpoint_url=f"http://{host}:{port}",
            s3_bucket="unused",
            s3_access_key=SecretStr(MINIO_ACCESS_KEY),
            s3_secret_key=SecretStr(MINIO_SECRET_KEY),
        )
    finally:
        container.stop()


@pytest.fixture
def alembic_config(database_url: str) -> Config:
    config = Config(ROOT / "alembic.ini")
    config.attributes["database_url"] = database_url
    config.attributes["configure_logger"] = False  # keep pytest's log capture
    return config


TABLES = (
    "web_sessions",
    "login_attempts",
    "llm_calls",
    "corrections",
    "audit_events",
    "jobs",
    "extractions",
    "documents",
    "api_keys",
    "users",
    "purchase_order_lines",
    "purchase_orders",
    "suppliers",
    "tenants",
)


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
