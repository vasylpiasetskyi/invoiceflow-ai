"""FastAPI dependencies for app-wide services set up in the lifespan."""

from datetime import UTC, date, datetime
from typing import Annotated

from fastapi import Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession

from invoiceflow.db.session import get_session
from invoiceflow.settings import Settings
from invoiceflow.storage.base import Storage


def get_app_settings(request: Request) -> Settings:
    settings: Settings = request.app.state.settings
    return settings


def get_storage(request: Request) -> Storage:
    storage: Storage = request.app.state.storage
    return storage


def get_today() -> date:
    """The reference date for date checks: today in UTC. Tests override it."""
    return datetime.now(UTC).date()


AppSettings = Annotated[Settings, Depends(get_app_settings)]
StorageDep = Annotated[Storage, Depends(get_storage)]
SessionDep = Annotated[AsyncSession, Depends(get_session)]
Today = Annotated[date, Depends(get_today)]
