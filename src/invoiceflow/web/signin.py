"""Sign in, "View demo" and sign out."""

from datetime import timedelta
from typing import Annotated

from fastapi import APIRouter, Form, HTTPException, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from invoiceflow.api.deps import AppSettings, SessionDep
from invoiceflow.auth.sessions import NewSession, end_session, start_session
from invoiceflow.auth.signin import SignInError, SignInLimits, TooManyAttemptsError, sign_in
from invoiceflow.db.models import User
from invoiceflow.demo.seed import DEMO_TENANT, VISITOR_EMAIL
from invoiceflow.settings import Settings
from invoiceflow.web.auth import COOKIE, HOME, CurrentUser, MaybeUser, SameOrigin, safe_next
from invoiceflow.web.rendering import render

router = APIRouter(include_in_schema=False)


def client_ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def _sign_in_page(
    request: Request, *, next_page: str, email: str = "", error: str | None = None, status: int
) -> HTMLResponse:
    return render(
        request,
        "login.html",
        {"next": next_page, "email": email, "error": error},
        status=status,
    )


@router.get("/login", response_class=HTMLResponse)
async def sign_in_page(request: Request, signed_in: MaybeUser, next: str | None = None) -> Response:
    if signed_in is not None:
        return RedirectResponse(safe_next(next), status_code=status.HTTP_303_SEE_OTHER)
    return _sign_in_page(request, next_page=safe_next(next), status=status.HTTP_200_OK)


@router.post("/login", dependencies=[SameOrigin], response_class=HTMLResponse)
async def sign_in_form(
    request: Request,
    session: SessionDep,
    settings: AppSettings,
    email: Annotated[str, Form(max_length=320)] = "",
    password: Annotated[str, Form(max_length=1024)] = "",
    next: Annotated[str, Form(max_length=2000)] = "",
) -> Response:
    limits = SignInLimits(
        max_failures_per_email=settings.login_max_failures_per_email,
        max_failures_per_ip=settings.login_max_failures_per_ip,
        window=timedelta(minutes=settings.login_window_minutes),
    )
    try:
        user, tenant_name = await sign_in(
            session, email=email, password=password, client_ip=client_ip(request), limits=limits
        )
    except SignInError as error:
        await session.commit()  # keep the failed attempt
        code = (
            status.HTTP_429_TOO_MANY_REQUESTS
            if isinstance(error, TooManyAttemptsError)
            else status.HTTP_401_UNAUTHORIZED
        )
        return _sign_in_page(
            request, next_page=safe_next(next), email=email, error=str(error), status=code
        )

    new = await _new_session(request, session, settings, user, tenant_name)
    return signed_in_response(new, settings, safe_next(next))


@router.post("/demo", dependencies=[SameOrigin])
async def view_demo(request: Request, session: SessionDep, settings: AppSettings) -> Response:
    """A read-only session on the demo tenant, for anyone: no account needed."""
    visitor = await session.scalar(select(User).where(User.email == VISITOR_EMAIL))
    if visitor is None:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="The demo is not loaded yet. An admin loads it with: invoiceflow seed-demo",
        )
    new = await _new_session(request, session, settings, visitor, DEMO_TENANT)
    return signed_in_response(new, settings, HOME)


async def _new_session(
    request: Request, session: AsyncSession, settings: Settings, user: User, tenant_name: str
) -> NewSession:
    """A new session every time; the one this browser had (if any) ends. Commits."""
    if old := request.cookies.get(COOKIE):
        await end_session(session, old)
    max_age = timedelta(hours=settings.session_max_age_hours)
    new = await start_session(session, user, tenant_name, max_age=max_age)
    await session.commit()
    return new


def signed_in_response(
    new: NewSession, settings: Settings, location: str, *, max_age: timedelta | None = None
) -> Response:
    """A redirect that sets the session cookie, for as long as the session lasts."""
    lasts = max_age or timedelta(hours=settings.session_max_age_hours)
    response = RedirectResponse(location, status_code=status.HTTP_303_SEE_OTHER)
    response.set_cookie(
        COOKIE,
        new.token,
        max_age=int(lasts.total_seconds()),
        path="/",
        secure=settings.session_cookie_secure,
        httponly=True,
        samesite="lax",
    )
    return response


@router.post("/logout")
async def sign_out(
    request: Request, signed_in: CurrentUser, session: SessionDep, settings: AppSettings
) -> Response:
    if token := request.cookies.get(COOKIE):
        await end_session(session, token)
        await session.commit()
    response = RedirectResponse("/", status_code=status.HTTP_303_SEE_OTHER)
    response.delete_cookie(
        COOKIE, path="/", secure=settings.session_cookie_secure, httponly=True, samesite="lax"
    )
    return response
