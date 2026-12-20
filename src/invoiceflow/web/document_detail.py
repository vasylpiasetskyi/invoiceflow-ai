"""One document: the PDF next to what was read from it, the checks, the routing, the trail."""

import uuid
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Any
from urllib.parse import urlsplit

from fastapi import APIRouter, HTTPException, Query, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse
from pydantic import TypeAdapter, ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from invoiceflow.api.deps import AppSettings, SessionDep, StorageDep
from invoiceflow.api.routes.documents import stored_routing
from invoiceflow.auth.sessions import SignedIn
from invoiceflow.checks import CheckName, CheckReport, Outcome
from invoiceflow.db.models import (
    AuditAction,
    AuditEvent,
    Correction,
    Document,
    DocumentStatus,
    ExtractionSource,
    Role,
)
from invoiceflow.db.repositories import DocumentRepository
from invoiceflow.demo.seed import SEED_EMAIL
from invoiceflow.documents.export import stored_checks, stored_invoice
from invoiceflow.extraction.schema import Invoice
from invoiceflow.review import RoutingReason
from invoiceflow.settings import Settings
from invoiceflow.storage.base import Storage
from invoiceflow.web.app_pages import page_context
from invoiceflow.web.auth import CurrentUser
from invoiceflow.web.documents import IN_PROGRESS
from invoiceflow.web.rendering import STATUS_LABELS, money, render
from invoiceflow.web.security import content_security_policy

router = APIRouter(prefix="/app", include_in_schema=False)

# The invoice's header fields, in the order a person reads an invoice.
FIELDS = (
    ("supplier_name", "Supplier"),
    ("supplier_tax_id", "Supplier tax ID"),
    ("invoice_number", "Invoice number"),
    ("invoice_date", "Invoice date"),
    ("due_date", "Due date"),
    ("po_number", "PO number"),
    ("currency", "Currency"),
    ("subtotal", "Subtotal"),
    ("tax", "Tax"),
    ("total", "Total"),
)
FIELD_LABELS = dict(FIELDS)
CHECK_TITLES = {
    CheckName.REQUIRED_FIELDS: "Required fields",
    CheckName.ARITHMETIC: "Arithmetic",
    CheckName.DATE_SANITY: "Dates",
    CheckName.PO_MATCH: "PO match",
    CheckName.DUPLICATE: "Duplicate",
}
OUTCOME_LABELS = {Outcome.PASSED: "Passed", Outcome.FAILED: "Failed", Outcome.SKIPPED: "Skipped"}
OUTCOME_TONES = {Outcome.PASSED: "ok", Outcome.FAILED: "bad", Outcome.SKIPPED: "idle"}
_STAMPS = {  # the stamp on the page: what a person would write on the paper
    DocumentStatus.AUTO_APPROVED: "Auto-approved",
    DocumentStatus.NEEDS_REVIEW: "Needs review",
    DocumentStatus.APPROVED: "Approved",
    DocumentStatus.REJECTED: "Rejected",
    DocumentStatus.FAILED: "Failed",
}


def show(value: object) -> str:
    """A field value as the page prints it."""
    if value is None or value == "":
        return ""
    if isinstance(value, Decimal):
        return money(value)
    if isinstance(value, date | datetime):
        return value.strftime("%d %b %Y")
    return str(value)


def _stored_value(field: str, value: Any) -> str:
    """A value from a correction row (stored as JSON) in the page's format."""
    info = Invoice.model_fields.get(field)
    if info is None or info.annotation is None or value is None:
        return show(value)
    try:
        return show(TypeAdapter(info.annotation).validate_python(value))
    except ValidationError:
        return str(value)


@dataclass(frozen=True)
class Field:
    name: str
    label: str
    value: str
    was: str | None  # what the model read, when a reviewer changed it


@dataclass(frozen=True)
class Step:
    """One line of the audit trail."""

    at: datetime
    title: str
    actor: str
    notes: list[str]


def _fields(invoice: Invoice | None, corrections: list[Correction]) -> list[Field]:
    if invoice is None:
        return []
    first_old: dict[str, Any] = {}  # the value before the first change: what the model read
    for correction in corrections:
        first_old.setdefault(correction.field, correction.old_value)
    return [
        Field(
            name,
            label,
            show(getattr(invoice, name)),
            _stored_value(name, first_old[name]) if name in first_old else None,
        )
        for name, label in FIELDS
    ]


def _actor(event: AuditEvent, emails: dict[uuid.UUID, str]) -> str:
    if event.actor_id is None:
        return "Worker"
    email = emails.get(event.actor_id, "A former user")
    return "Demo seed" if email == SEED_EMAIL else email


def _notes(event: AuditEvent) -> list[str]:
    details: dict[str, Any] = event.details or {}
    match event.action:
        case AuditAction.UPLOADED:
            return [str(details.get("filename", ""))]
        case AuditAction.PROCESSING_STARTED if "recorded_answer" in details:
            return [f"Replayed the answer {details.get('model', 'the model')} gave in an eval run."]
        case AuditAction.PROCESSING_STARTED if "attempt" in details:
            return [f"Attempt {details['attempt']}."]
        case AuditAction.RETRY_SCHEDULED | AuditAction.FAILED:
            return [str(details.get("error", ""))]
        case AuditAction.CORRECTED:
            changed = [
                FIELD_LABELS.get(change.get("field", ""), change.get("field", ""))
                for change in details.get("changes", [])
            ]
            failing = [_check_title(name) for name in details.get("failed_checks", [])]
            after = f"Still failing: {', '.join(failing)}." if failing else "All checks pass now."
            return [f"Changed {', '.join(changed)}.", after]
        case AuditAction.APPROVED if details.get("comment"):
            return [str(details["comment"])]
        case AuditAction.REJECTED if details.get("reason"):
            return [str(details["reason"])]
    return []


def _check_title(name: str) -> str:
    try:
        return CHECK_TITLES[CheckName(name)]
    except ValueError:
        return name


_TITLES = {
    AuditAction.UPLOADED: "Uploaded",
    AuditAction.PROCESSING_STARTED: "Processing started",
    AuditAction.RETRY_SCHEDULED: "Retry scheduled",
    AuditAction.FAILED: "Failed",
    AuditAction.CORRECTED: "Corrected",
    AuditAction.APPROVED: "Approved",
    AuditAction.REJECTED: "Rejected",
}


def _steps(events: list[AuditEvent], emails: dict[uuid.UUID, str]) -> list[Step]:
    steps = []
    for event in events:
        if event.action == AuditAction.ROUTED:
            title = f"Routed: {STATUS_LABELS[DocumentStatus(event.status_after)].lower()}"
        else:
            title = _TITLES.get(AuditAction(event.action), event.action)
        notes = [note for note in _notes(event) if note]
        steps.append(Step(event.created_at, title, _actor(event, emails), notes))
    return steps


def _reason_text(reason: RoutingReason) -> str:
    """A routing reason as a sentence: the check's title, not its code name."""
    text = reason.message
    if reason.check is not None and ": " in text:
        text = f"{CHECK_TITLES[reason.check]} failed: {text.split(': ', 1)[1]}"
    return text[:1].upper() + text[1:]


def _origin(url: str) -> str | None:
    """scheme://host[:port] of an http(s) URL, for the page's frame-src."""
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        return None
    return f"{parts.scheme}://{parts.netloc}"


async def _document(
    session: SessionDep, signed_in: CurrentUser, document_id: uuid.UUID
) -> tuple[DocumentRepository, Document]:
    documents = DocumentRepository(session, signed_in.principal.tenant_id)
    document = await documents.get(document_id)
    if document is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="There is no such document here.")
    return documents, document


@dataclass(frozen=True)
class Notice:
    """A line at the top of the page about what just happened."""

    tone: str  # ok, warn or bad (see TONE_CLASSES)
    text: str


@dataclass(frozen=True)
class CorrectionForm:
    """The correction form as sent, when it has to be shown again with its errors."""

    values: dict[str, str]
    errors: dict[str, str]


def edit_value(value: object) -> str:
    """A field value as a form input holds it: plain, so it parses back unchanged."""
    if value is None:
        return ""
    if isinstance(value, date):
        return value.isoformat()
    return str(value)


_DONE = {"approved": "Approved.", "rejected": "Rejected."}


def _done_notice(done: str | None, checks: CheckReport | None) -> Notice | None:
    """The notice after a review action redirected here (?done=...)."""
    if done in _DONE:
        return Notice("ok", _DONE[done])
    if done != "corrected":
        return None
    failing = [CHECK_TITLES[name] for name in checks.failed()] if checks else []
    if failing:
        return Notice("warn", f"Saved. The checks ran again; still failing: {', '.join(failing)}.")
    return Notice("ok", "Saved. The checks ran again and all pass.")


@router.get("/documents/{document_id}", response_class=HTMLResponse)
async def document_page(
    request: Request,
    document_id: uuid.UUID,
    signed_in: CurrentUser,
    session: SessionDep,
    storage: StorageDep,
    settings: AppSettings,
    done: Annotated[str | None, Query(max_length=20)] = None,
) -> HTMLResponse:
    return await render_document(
        request, signed_in, session, storage, settings, document_id, done=done
    )


async def render_document(
    request: Request,
    signed_in: SignedIn,
    session: AsyncSession,
    storage: Storage,
    settings: Settings,
    document_id: uuid.UUID,
    *,
    done: str | None = None,
    notice: Notice | None = None,
    form: CorrectionForm | None = None,
    status_code: int = status.HTTP_200_OK,
) -> HTMLResponse:
    """The page, also for a review action that has to show it again (an error, a 409)."""
    documents, document = await _document(session, signed_in, document_id)
    extraction = (await documents.latest_extractions([document.id])).get(document.id)
    job = (await documents.latest_jobs([document.id])).get(document.id)
    corrections = await documents.corrections(document.id)
    events = await documents.events(document.id)
    emails = await documents.user_emails({e.actor_id for e in events if e.actor_id})
    invoice = stored_invoice(extraction)
    checks = stored_checks(extraction)
    routing = stored_routing(extraction)
    pdf_url = await storage.presigned_url(
        document.storage_key, expires_in=settings.download_url_seconds
    )
    origin = _origin(pdf_url)
    current = DocumentStatus(document.status)
    correcting = form is not None  # the form came back from a correction: keep it open
    if form is None:
        values = {name: edit_value(getattr(invoice, name, None)) for name, _ in FIELDS}
        form = CorrectionForm(values, {})

    response = render(
        request,
        "document.html",
        page_context(
            signed_in,
            section="documents",
            document=document,
            status=current,
            stamp=_STAMPS.get(current),
            polling=document.status in IN_PROGRESS,
            can_review=signed_in.principal.role == Role.ADMIN
            and current == DocumentStatus.NEEDS_REVIEW,
            notice=notice or _done_notice(done, checks),
            form=form,
            correcting=correcting,
            FIELDS=FIELDS,
            extraction=extraction,
            read_by_model=extraction is not None and extraction.source == ExtractionSource.MODEL,
            invoice=invoice,
            fields=_fields(invoice, corrections),
            checks=checks,
            reasons=[_reason_text(r) for r in routing.reasons] if routing else [],
            error=(extraction.error if extraction else None) or (job.last_error if job else None),
            steps=_steps(events, emails),
            pdf_url=pdf_url if origin else None,
            CHECK_TITLES=CHECK_TITLES,
            OUTCOME_LABELS=OUTCOME_LABELS,
            OUTCOME_TONES=OUTCOME_TONES,
        ),
        status=status_code,
    )
    if request.headers.get("HX-Request") and document.status not in IN_PROGRESS:
        # The page's own poll found the document done: reload it whole, so the header
        # gets its stamp too (the poll only swaps the details column).
        response.headers["HX-Refresh"] = "true"
    if origin:
        response.headers["Content-Security-Policy"] = content_security_policy(frame_src=origin)
    return response


@router.get("/documents/{document_id}/file")
async def document_file(
    document_id: uuid.UUID,
    signed_in: CurrentUser,
    session: SessionDep,
    storage: StorageDep,
    settings: AppSettings,
) -> RedirectResponse:
    """The original PDF, by a fresh short-lived link: a link on a page never goes stale."""
    _, document = await _document(session, signed_in, document_id)
    url = await storage.presigned_url(
        document.storage_key, expires_in=settings.download_url_seconds
    )
    return RedirectResponse(url, status_code=status.HTTP_303_SEE_OTHER)
