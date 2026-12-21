"""Create users and resolve an API key to the user and tenant behind it."""

import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from invoiceflow.auth.keys import KEY_PREFIX, NewKey, generate_key, hash_key
from invoiceflow.db.models import ApiKey, Role, Tenant, User

# `last_used_at` is written at most this often per key, not on every request.
TOUCH_INTERVAL = timedelta(minutes=5)


class UserExistsError(ValueError):
    """A user with this email already exists."""


@dataclass(frozen=True)
class Principal:
    """Who is calling: resolved on every request from an API key or a web session."""

    user_id: uuid.UUID
    email: str
    role: Role
    tenant_id: uuid.UUID
    tenant_name: str
    api_key_id: uuid.UUID | None = None  # set when the caller used an API key
    session_id: uuid.UUID | None = None  # set when the caller is a signed-in browser
    # Set when the tenant is a visitor's sandbox: when it and its files are deleted.
    tenant_expires_at: datetime | None = None

    @property
    def in_sandbox(self) -> bool:
        return self.tenant_expires_at is not None

    @property
    def is_admin(self) -> bool:
        return self.role is Role.ADMIN


def normalize_email(email: str) -> str:
    """Lower-case and trimmed. A light check only: no email is ever sent."""
    cleaned = email.strip().lower()
    local, at, domain = cleaned.partition("@")
    if not (local and at and "." in domain) or " " in cleaned or "@" in domain:
        raise ValueError(f"not an email address: {email!r}")
    return cleaned


async def create_user(
    session: AsyncSession, *, email: str, role: Role, tenant_name: str
) -> tuple[User, NewKey]:
    """Create a user (and its tenant, if new) with a first API key. The caller commits."""
    address = normalize_email(email)
    name = tenant_name.strip()
    if not name:
        raise ValueError("the tenant name is empty")
    if await session.scalar(select(User.id).where(User.email == address)) is not None:
        raise UserExistsError(f"a user with email {address} already exists")

    tenant = await session.scalar(select(Tenant).where(Tenant.name == name))
    if tenant is None:
        tenant = Tenant(name=name)
        session.add(tenant)
        await session.flush()
    user = User(tenant_id=tenant.id, email=address, role=role)
    session.add(user)
    await session.flush()

    new_key = generate_key()
    session.add(
        ApiKey(
            tenant_id=tenant.id,
            user_id=user.id,
            key_hash=new_key.key_hash,
            prefix=new_key.prefix,
        )
    )
    await session.flush()
    return user, new_key


async def authenticate(session: AsyncSession, key: str) -> Principal | None:
    """The caller behind a key, or None for an unknown or revoked key."""
    if not key.startswith(KEY_PREFIX):
        return None
    row = (
        await session.execute(
            select(ApiKey.id, User.id, User.email, User.role, Tenant.id, Tenant.name)
            .join(User, (User.id == ApiKey.user_id) & (User.tenant_id == ApiKey.tenant_id))
            .join(Tenant, Tenant.id == ApiKey.tenant_id)
            .where(ApiKey.key_hash == hash_key(key), ApiKey.revoked_at.is_(None))
        )
    ).one_or_none()
    if row is None:
        return None
    key_id, user_id, email, role, tenant_id, tenant_name = row
    return Principal(
        user_id=user_id,
        email=email,
        role=Role(role),
        tenant_id=tenant_id,
        tenant_name=tenant_name,
        api_key_id=key_id,
    )


async def touch_key(session: AsyncSession, key_id: uuid.UUID) -> None:
    """Record that a key was used, at most once per TOUCH_INTERVAL. The caller commits."""
    await session.execute(
        update(ApiKey)
        .where(
            ApiKey.id == key_id,
            or_(ApiKey.last_used_at.is_(None), ApiKey.last_used_at < func.now() - TOUCH_INTERVAL),
        )
        .values(last_used_at=func.now())
    )
