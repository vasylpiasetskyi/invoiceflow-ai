"""Pages for signed-in users, under /app."""

from typing import Any

from fastapi import APIRouter, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse

from invoiceflow.auth.sessions import SignedIn
from invoiceflow.db.models import Role
from invoiceflow.demo.seed import DEMO_TENANT
from invoiceflow.web.auth import HOME, CurrentUser
from invoiceflow.web.rendering import render

router = APIRouter(prefix="/app", include_in_schema=False)


def page_context(signed_in: SignedIn, **values: Any) -> dict[str, Any]:
    """What every signed-in page needs: the user, their role and the CSRF token."""
    return {
        "user": signed_in.principal,
        "is_admin": signed_in.principal.role is Role.ADMIN,
        "is_demo": signed_in.principal.tenant_name == DEMO_TENANT,
        "csrf_token": signed_in.csrf_token,
        **values,
    }


@router.get("")
async def app_home(signed_in: CurrentUser) -> RedirectResponse:
    return RedirectResponse(HOME, status_code=status.HTTP_303_SEE_OTHER)


@router.get("/documents", response_class=HTMLResponse)
async def documents_page(request: Request, signed_in: CurrentUser) -> HTMLResponse:
    return render(request, "documents.html", page_context(signed_in, section="documents"))
