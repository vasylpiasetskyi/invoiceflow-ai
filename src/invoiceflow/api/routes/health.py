"""Liveness (`/health`) and readiness (`/ready`) endpoints."""

from typing import Literal

from fastapi import APIRouter, Request, Response, status
from pydantic import BaseModel

from invoiceflow.health.probes import Probe, run_probes

router = APIRouter(tags=["health"])


class HealthResponse(BaseModel):
    status: Literal["ok"]


class CheckResult(BaseModel):
    ok: bool
    duration_ms: float
    error: str | None = None


class ReadinessResponse(BaseModel):
    status: Literal["ok", "fail"]
    checks: dict[str, CheckResult]


@router.get("/health")
async def health() -> HealthResponse:
    """The process is up. Checks nothing else, so restarts are not caused by a slow DB."""
    return HealthResponse(status="ok")


@router.get(
    "/ready",
    responses={status.HTTP_503_SERVICE_UNAVAILABLE: {"model": ReadinessResponse}},
)
async def ready(request: Request, response: Response) -> ReadinessResponse:
    """The database, storage and LLM endpoint are all reachable."""
    probes: list[Probe] = request.app.state.probes
    timeout: float = request.app.state.readiness_timeout_seconds

    results = await run_probes(probes, timeout)

    all_ok = all(result.ok for result in results)
    if not all_ok:
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    return ReadinessResponse(
        status="ok" if all_ok else "fail",
        checks={
            r.name: CheckResult(ok=r.ok, duration_ms=r.duration_ms, error=r.error) for r in results
        },
    )
