"""Shared helpers for API integration tests."""

import uuid
from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from invoiceflow.auth.keys import NewKey
from invoiceflow.auth.users import create_user
from invoiceflow.db.models import Role

Sessions = async_sessionmaker[AsyncSession]


@dataclass(frozen=True)
class TestUser:
    __test__ = False  # not a test class, despite the name

    key: NewKey
    user_id: uuid.UUID
    tenant_id: uuid.UUID

    @property
    def headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.key.key}"}


async def new_user(
    sessions: Sessions, email: str, role: Role = Role.ADMIN, tenant: str = "acme"
) -> TestUser:
    async with sessions() as session:
        user, key = await create_user(session, email=email, role=role, tenant_name=tenant)
        await session.commit()
    return TestUser(key=key, user_id=user.id, tenant_id=user.tenant_id)
