"""The async engine, the per-request session and the DB probe against a real Postgres."""

from collections.abc import AsyncIterator
from typing import Annotated

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from invoiceflow.db.session import create_engine, create_sessionmaker, get_session
from invoiceflow.health.probes import DatabaseProbe
from invoiceflow.settings import DatabaseSettings


@pytest.fixture
async def engine(database_url: str) -> AsyncIterator[AsyncEngine]:
    engine = create_engine(DatabaseSettings(database_url=SecretStr(database_url)))
    yield engine
    await engine.dispose()


@pytest.mark.anyio
async def test_database_probe_passes(engine: AsyncEngine) -> None:
    await DatabaseProbe(engine).check()


def test_get_session_gives_each_request_a_working_session(database_url: str) -> None:
    app = FastAPI()

    @app.get("/db-name")
    async def db_name(session: Annotated[AsyncSession, Depends(get_session)]) -> str:
        return (await session.execute(text("SELECT current_database()"))).scalar_one()

    engine = create_engine(DatabaseSettings(database_url=SecretStr(database_url)))
    app.state.sessionmaker = create_sessionmaker(engine)

    with TestClient(app) as client:
        first = client.get("/db-name")
        second = client.get("/db-name")

    assert first.status_code == second.status_code == 200
    assert first.json() == database_url.rsplit("/", 1)[-1]
