"""Public web pages."""

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse

from invoiceflow.api.deps import AppSettings
from invoiceflow.web import landing
from invoiceflow.web.rendering import render

router = APIRouter(include_in_schema=False)


@router.get("/", response_class=HTMLResponse)
async def landing_page(request: Request, settings: AppSettings) -> HTMLResponse:
    return render(
        request,
        "landing.html",
        {
            "figures": landing.FIGURES,
            "model": landing.MODEL,
            "caught_lower_bound": landing.CAUGHT_LOWER_BOUND,
            "report_url": landing.REPORT_URL,
            "source_url": landing.SOURCE_URL,
            "sandbox_enabled": settings.demo_uploads_enabled,
            "sandbox_hours": settings.sandbox_retention_hours,
        },
    )
