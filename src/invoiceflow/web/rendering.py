"""Jinja2 templates and static files for the web pages."""

import hashlib
from datetime import UTC, date, datetime
from decimal import Decimal
from functools import cache
from pathlib import Path
from typing import Any

from fastapi import Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates

from invoiceflow.db.models import DocumentStatus

WEB_DIR = Path(__file__).parent
STATIC_DIR = WEB_DIR / "static"
TEMPLATES_DIR = WEB_DIR / "templates"


@cache
def static_url(name: str) -> str:
    """The file's URL with a content hash, so browsers may cache it for good."""
    digest = hashlib.sha256((STATIC_DIR / name).read_bytes()).hexdigest()[:12]
    return f"/static/{name}?v={digest}"


def money(value: Decimal | None) -> str:
    """12345.6 -> 12,345.60. Amounts keep their own decimals beyond two."""
    if value is None:
        return ""
    # A misread third decimal (2724.255) must stay visible, not be rounded away.
    exponent = value.as_tuple().exponent
    decimals = max(2, -exponent) if isinstance(exponent, int) else 2
    return f"{value:,.{decimals}f}"


def when(value: datetime | None) -> str:
    """A stored time, in UTC: 20 Dec 2026, 10:31."""
    if value is None:
        return ""
    return value.astimezone(UTC).strftime("%d %b %Y, %H:%M")


def day(value: date | None) -> str:
    """A calendar date: 29 Apr 2026."""
    return value.strftime("%d %b %Y") if value else ""


STATUS_LABELS = {
    DocumentStatus.QUEUED: "Queued",
    DocumentStatus.PROCESSING: "Processing",
    DocumentStatus.AUTO_APPROVED: "Auto-approved",
    DocumentStatus.NEEDS_REVIEW: "Needs review",
    DocumentStatus.APPROVED: "Approved",
    DocumentStatus.REJECTED: "Rejected",
    DocumentStatus.FAILED: "Failed",
}
# The colour family of each status: ok, warn, bad or idle (see styles/app.css).
STATUS_TONES = {
    DocumentStatus.QUEUED: "idle",
    DocumentStatus.PROCESSING: "idle",
    DocumentStatus.AUTO_APPROVED: "ok",
    DocumentStatus.NEEDS_REVIEW: "warn",
    DocumentStatus.APPROVED: "ok",
    DocumentStatus.REJECTED: "bad",
    DocumentStatus.FAILED: "bad",
}


# Full class names, so Tailwind finds them here (styles/app.css lists this file).
TONE_CLASSES = {
    "ok": "bg-ok-wash text-ok",
    "warn": "bg-warn-wash text-warn",
    "bad": "bg-bad-wash text-bad",
    "idle": "bg-idle-wash text-idle",
}


templates = Jinja2Templates(directory=TEMPLATES_DIR)
templates.env.globals["static_url"] = static_url
templates.env.globals["STATUS_LABELS"] = STATUS_LABELS
templates.env.globals["STATUS_TONES"] = STATUS_TONES
templates.env.globals["TONE_CLASSES"] = TONE_CLASSES
templates.env.filters["money"] = money
templates.env.filters["when"] = when
templates.env.filters["day"] = day


def render(
    request: Request, template: str, context: dict[str, Any] | None = None, *, status: int = 200
) -> HTMLResponse:
    values = {"budget_paused": getattr(request.state, "llm_budget", "ok") == "paused"}
    values.update(context or {})
    return templates.TemplateResponse(request, template, values, status_code=status)
