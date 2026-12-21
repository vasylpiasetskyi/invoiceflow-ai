"""Server-side web sessions: a random token in an HttpOnly cookie, its hash in Postgres."""

import hashlib
import secrets
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from invoiceflow.auth.users import Principal
from invoiceflow.db.models import Role, Tenant, User, WebSession

# `last_seen_at` is written at most this often per session, not on every request.
TOUCH_INTERVAL = timedelta(minutes=5)


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


@dataclass(frozen=True)
class NewSession:
    token: str  # goes into the cookie; never stored
    principal: Principal
    csrf_token: str


@dataclass(frozen=True)
class SignedIn:
    principal: Principal
    csrf_token: str


async def start_session(
    session: AsyncSession,
    user: User,
    tenant_name: str,
    *,
    max_age: timedelta,
    tenant_expires_at: datetime | None = None,
) -> NewSession:
    """A new session for the user. Expired sessions of every user are removed on the way.
    The caller commits."""
    await session.execute(delete(WebSession).where(WebSession.expires_at < func.now()))
    token = secrets.token_urlsafe(32)
    row = WebSession(
        tenant_id=user.tenant_id,
        user_id=user.id,
        token_hash=_hash(token),
        csrf_token=secrets.token_urlsafe(32),
        expires_at=func.now() + max_age,
    )
    session.add(row)
    await session.flush()
    principal = Principal(
        user_id=user.id,
        email=user.email,
        role=Role(user.role),
        tenant_id=user.tenant_id,
        tenant_name=tenant_name,
        session_id=row.id,
        tenant_expires_at=tenant_expires_at,
    )
    return NewSession(token=token, principal=principal, csrf_token=row.csrf_token)


async def resolve_session(session: AsyncSession, token: str) -> SignedIn | None:
    """The signed-in user behind a cookie token, or None if it is unknown or expired."""
    row = (
        await session.execute(
            select(WebSession.id, WebSession.csrf_token, User, Tenant.name, Tenant.expires_at)
            .join(User, (User.id == WebSession.user_id) & (User.tenant_id == WebSession.tenant_id))
            .join(Tenant, Tenant.id == WebSession.tenant_id)
            .where(WebSession.token_hash == _hash(token), WebSession.expires_at > func.now())
        )
    ).one_or_none()
    if row is None:
        return None
    session_id, csrf_token, user, tenant_name, tenant_expires_at = row
    principal = Principal(
        user_id=user.id,
        email=user.email,
        role=Role(user.role),
        tenant_id=user.tenant_id,
        tenant_name=tenant_name,
        session_id=session_id,
        tenant_expires_at=tenant_expires_at,
    )
    return SignedIn(principal=principal, csrf_token=csrf_token)


async def touch_session(session: AsyncSession, session_id: uuid.UUID) -> None:
    """Record that a session was used, at most once per TOUCH_INTERVAL. The caller commits."""
    await session.execute(
        update(WebSession)
        .where(
            WebSession.id == session_id,
            WebSession.last_seen_at < func.now() - TOUCH_INTERVAL,
        )
        .values(last_seen_at=func.now())
    )


async def end_session(session: AsyncSession, token: str) -> None:
    """Delete the session behind a token, if there is one. The caller commits."""
    await session.execute(delete(WebSession).where(WebSession.token_hash == _hash(token)))
