"""Async database engine."""

from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from invoiceflow.settings import Settings


def create_engine(settings: Settings) -> AsyncEngine:
    # pool_pre_ping: drop dead connections (e.g. after a DB restart) instead of failing a request.
    return create_async_engine(settings.database_url.get_secret_value(), pool_pre_ping=True)
