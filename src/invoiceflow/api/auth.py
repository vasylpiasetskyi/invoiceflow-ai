"""FastAPI dependencies: Bearer API key to `Principal`, and the admin role check."""

from typing import Annotated

from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.ext.asyncio import AsyncSession

from invoiceflow.auth.users import Principal, authenticate, touch_key
from invoiceflow.db.session import get_session

_bearer = HTTPBearer(auto_error=False, description="API key from `invoiceflow create-user`")


def _unauthorized() -> HTTPException:
    # One message for a missing, unknown or revoked key: no hint which one it was.
    return HTTPException(
        status.HTTP_401_UNAUTHORIZED,
        detail="missing or invalid API key",
        headers={"WWW-Authenticate": "Bearer"},
    )


async def get_principal(
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> Principal:
    if credentials is None:
        raise _unauthorized()
    principal = await authenticate(session, credentials.credentials)
    if principal is None:
        raise _unauthorized()
    if principal.api_key_id is not None:
        await touch_key(session, principal.api_key_id)
    await session.commit()
    return principal


async def require_admin(principal: Annotated[Principal, Depends(get_principal)]) -> Principal:
    if not principal.is_admin:
        raise HTTPException(status.HTTP_403_FORBIDDEN, detail="this action needs the admin role")
    return principal


CurrentUser = Annotated[Principal, Depends(get_principal)]
AdminUser = Annotated[Principal, Depends(require_admin)]
