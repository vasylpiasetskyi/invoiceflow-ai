"""Who am I: checks an API key and shows its user, role and tenant."""

import uuid

from fastapi import APIRouter
from pydantic import BaseModel

from invoiceflow.api.auth import CurrentUser
from invoiceflow.db.models import Role

router = APIRouter(tags=["auth"])


class TenantOut(BaseModel):
    id: uuid.UUID
    name: str


class MeOut(BaseModel):
    email: str
    role: Role
    tenant: TenantOut


@router.get("/me")
async def me(principal: CurrentUser) -> MeOut:
    return MeOut(
        email=principal.email,
        role=principal.role,
        tenant=TenantOut(id=principal.tenant_id, name=principal.tenant_name),
    )
