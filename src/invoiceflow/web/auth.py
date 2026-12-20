"""Who is signed in to the web app, and the checks every unsafe web request passes.

- A session cookie (HttpOnly, SameSite=Lax) names a server-side session.
- Every unsafe request of a signed-in page sends the session's CSRF token: the hidden
  `csrf_token` form field, or the `X-CSRF-Token` header that HTMX adds to every request.
- Requests made before there is a session (sign-in, "View demo") must come from a page
  of this site: their `Origin` (or `Referer`) host must be the request's host.
"""

import hmac
from typing import Annotated
from urllib.parse import quote, urlsplit

from fastapi import Depends, FastAPI, HTTPException, Request, status
from fastapi.responses import RedirectResponse, Response

from invoiceflow.api.deps import SessionDep
from invoiceflow.auth.sessions import SignedIn, resolve_session, touch_session
from invoiceflow.db.models import Role

COOKIE = "invoiceflow_session"
CSRF_FIELD = "csrf_token"
CSRF_HEADER = "X-CSRF-Token"
HOME = "/app/documents"
_UNSAFE = frozenset({"POST", "PUT", "PATCH", "DELETE"})


class SignInRequiredError(Exception):
    """No valid session: the browser is sent to the sign-in page."""


async def _signed_in(request: Request, session: SessionDep) -> SignedIn | None:
    token = request.cookies.get(COOKIE)
    if not token:
        return None
    signed_in = await resolve_session(session, token)
    if signed_in is not None and signed_in.principal.session_id is not None:
        await touch_session(session, signed_in.principal.session_id)
        await session.commit()
    return signed_in


async def optional_user(request: Request, session: SessionDep) -> SignedIn | None:
    return await _signed_in(request, session)


async def require_user(request: Request, session: SessionDep) -> SignedIn:
    signed_in = await _signed_in(request, session)
    if signed_in is None:
        raise SignInRequiredError()
    if request.method in _UNSAFE:
        await _check_csrf(request, signed_in)
    return signed_in


async def require_admin(signed_in: Annotated[SignedIn, Depends(require_user)]) -> SignedIn:
    if signed_in.principal.role is not Role.ADMIN:
        raise HTTPException(status.HTTP_403_FORBIDDEN, detail="This needs the admin role.")
    return signed_in


async def _check_csrf(request: Request, signed_in: SignedIn) -> None:
    sent = request.headers.get(CSRF_HEADER)
    if sent is None and request.headers.get("content-type", "").startswith(
        ("application/x-www-form-urlencoded", "multipart/form-data")
    ):
        value = (await request.form()).get(CSRF_FIELD)
        sent = value if isinstance(value, str) else None
    if not sent or not hmac.compare_digest(sent, signed_in.csrf_token):
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            detail="This form has expired. Reload the page and try again.",
        )


def require_same_origin(request: Request) -> None:
    """For requests without a session yet: refuse those sent from another site."""
    source = request.headers.get("origin") or request.headers.get("referer")
    host = request.headers.get("host")
    if not source or not host or urlsplit(source).netloc != host:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            detail="This request did not come from this site. Open the page and try again.",
        )


def safe_next(target: str | None) -> str:
    """Where to go after sign-in: a page of the app, never another site."""
    if target and target.startswith("/app") and "\\" not in target and "//" not in target:
        return target
    return HOME


CurrentUser = Annotated[SignedIn, Depends(require_user)]
AdminUser = Annotated[SignedIn, Depends(require_admin)]
MaybeUser = Annotated[SignedIn | None, Depends(optional_user)]
SameOrigin = Depends(require_same_origin)


def install_sign_in_redirect(app: FastAPI) -> None:
    @app.exception_handler(SignInRequiredError)
    async def to_sign_in(request: Request, exc: SignInRequiredError) -> Response:
        target = request.url.path + (f"?{request.url.query}" if request.url.query else "")
        location = f"/login?next={quote(safe_next(target), safe='')}"
        if request.headers.get("hx-request"):
            # HTMX swaps the response into the page; tell it to load the page instead.
            return Response(
                status_code=status.HTTP_204_NO_CONTENT, headers={"HX-Redirect": location}
            )
        return RedirectResponse(location, status_code=status.HTTP_303_SEE_OTHER)
