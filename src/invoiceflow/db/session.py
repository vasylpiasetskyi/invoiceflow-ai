"""Async database engine and sessions.

Rules: one session per request (FastAPI dependency) and one per worker job;
no lazy loading, so relationships load explicitly (e.g. with `selectinload`).
"""

from collections.abc import AsyncIterator

from fastapi import Request
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from invoiceflow.settings import DatabaseSettings


def create_engine(settings: DatabaseSettings) -> AsyncEngine:
    # pool_pre_ping: drop dead connections (e.g. after a DB restart) instead of failing a request.
    return create_async_engine(settings.database_url.get_secret_value(), pool_pre_ping=True)


def create_sessionmaker(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    # expire_on_commit=False: objects stay readable after commit without a hidden reload,
    # which in async code would fail outside an awaited call.
    return async_sessionmaker(engine, expire_on_commit=False)


async def get_session(request: Request) -> AsyncIterator[AsyncSession]:
    """FastAPI dependency: one session per request, closed afterwards.

    Endpoints commit explicitly; anything not committed is rolled back on close.
    """
    sessionmaker: async_sessionmaker[AsyncSession] = request.app.state.sessionmaker
    async with sessionmaker() as session:
        yield session
