""" "Try it with your own PDF": open a private sandbox, only when DEMO_UPLOADS_ENABLED."""

from datetime import UTC, datetime, timedelta
from functools import lru_cache
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request, status
from fastapi.responses import Response

from invoiceflow.api.deps import AppSettings, SessionDep
from invoiceflow.auth.sessions import end_session, start_session
from invoiceflow.demo.sandbox import SandboxLimits, SandboxRefusedError, open_sandbox
from invoiceflow.masterdata.importer import MasterData, read_master_data
from invoiceflow.web.auth import COOKIE, SameOrigin
from invoiceflow.web.signin import client_ip, signed_in_response

router = APIRouter(include_in_schema=False)

PAUSED = (
    "Sandboxes are closed until 00:00 UTC: today's LLM budget is used up, so an "
    "upload would not be read before then. The demo is still open."
)


@lru_cache(maxsize=4)
def _master_data(dataset_dir: Path) -> MasterData:
    return read_master_data(dataset_dir / "suppliers.json", dataset_dir / "purchase_orders.json")


@router.post("/sandbox", dependencies=[SameOrigin])
async def open_visitor_sandbox(
    request: Request, session: SessionDep, settings: AppSettings
) -> Response:
    if not settings.demo_uploads_enabled:
        raise HTTPException(status.HTTP_404_NOT_FOUND)
    if getattr(request.state, "llm_budget", "ok") == "paused":
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, detail=PAUSED)

    limits = SandboxLimits.from_settings(settings)
    now = datetime.now(UTC)
    try:
        tenant, user = await open_sandbox(
            session,
            client_ip=client_ip(request),
            now=now,
            limits=limits,
            master=_master_data(settings.demo_dataset_dir),
        )
    except SandboxRefusedError as error:
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, detail=str(error)) from error

    if old := request.cookies.get(COOKIE):
        await end_session(session, old)
    # The session ends no later than the sandbox does.
    max_age = min(timedelta(hours=settings.session_max_age_hours), limits.retention)
    new = await start_session(
        session, user, tenant.name, max_age=max_age, tenant_expires_at=tenant.expires_at
    )
    await session.commit()
    return signed_in_response(new, settings, "/app/upload", max_age=max_age)
