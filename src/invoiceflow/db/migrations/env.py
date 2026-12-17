"""Alembic environment: runs migrations with the async engine.

The database URL comes from DATABASE_URL (never from alembic.ini). Tests can pass a
URL in `config.attributes["database_url"]` instead.
"""

import asyncio
from logging.config import fileConfig

from alembic import context
from sqlalchemy.engine import Connection

from invoiceflow.db import models  # noqa: F401  # registers the tables on Base.metadata
from invoiceflow.db.base import Base
from invoiceflow.db.session import create_engine
from invoiceflow.settings import DatabaseSettings

config = context.config

if config.config_file_name is not None and config.attributes.get("configure_logger", True):
    fileConfig(config.config_file_name)

target_metadata = Base.metadata


def _database_settings() -> DatabaseSettings:
    url = config.attributes.get("database_url")
    if url is not None:
        return DatabaseSettings(database_url=url)
    return DatabaseSettings()  # pyright: ignore[reportCallIssue]  # reads DATABASE_URL


def run_migrations_offline() -> None:
    """Print SQL instead of running it (`alembic upgrade head --sql`)."""
    url = _database_settings().database_url.get_secret_value()
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.run_migrations()


def _run_migrations(connection: Connection) -> None:
    context.configure(connection=connection, target_metadata=target_metadata)
    with context.begin_transaction():
        context.run_migrations()


async def run_migrations_online() -> None:
    engine = create_engine(_database_settings())
    try:
        async with engine.connect() as connection:
            await connection.run_sync(_run_migrations)
    finally:
        await engine.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    asyncio.run(run_migrations_online())
