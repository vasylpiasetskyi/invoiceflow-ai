"""Review in the browser: the queue, and correct, approve or reject one document.

The actions call the same service functions as the review API. After one, the browser
goes back to the document (post, redirect, get), which then says what happened.
"""

import uuid
from typing import Annotated, NoReturn

from fastapi import APIRouter, HTTPException, Query, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from pydantic import ValidationError

from invoiceflow.api.deps import AppSettings, SessionDep, StorageDep, Today
from invoiceflow.api.pagination import InvalidCursorError, decode_cursor, encode_cursor
from invoiceflow.db.models import DocumentStatus
from invoiceflow.db.repositories import DocumentFilter, DocumentRepository, Position
from invoiceflow.documents.review import (
    DocumentNotFoundError,
    NothingToCorrectError,
    NotInReviewError,
    ReviewError,
    approve_document,
    correct_document,
    reject_document,
)
from invoiceflow.extraction.schema import Invoice
from invoiceflow.web.app_pages import page_context
from invoiceflow.web.auth import AdminUser, CurrentUser
from invoiceflow.web.document_detail import (
    FIELD_LABELS,
    FIELDS,
    CorrectionForm,
    Notice,
    render_document,
)
from invoiceflow.web.documents import load_rows
from invoiceflow.web.rendering import STATUS_LABELS, render

router = APIRouter(prefix="/app", include_in_schema=False)

PAGE_SIZE = 25
MAX_TEXT = 2000  # comment and reason, as in the API


@router.get("/review", response_class=HTMLResponse)
async def review_queue(
    request: Request,
    signed_in: CurrentUser,
    session: SessionDep,
    cursor: Annotated[str | None, Query(max_length=200)] = None,
) -> HTMLResponse:
    """Documents waiting for a person, oldest first: the API's queue as a page."""
    documents = DocumentRepository(session, signed_in.principal.tenant_id)
    try:
        after = decode_cursor(cursor) if cursor else None
    except InvalidCursorError:
        after = None
    found = await documents.review_page(after=after, limit=PAGE_SIZE + 1)
    page = found[:PAGE_SIZE]
    next_cursor = (
        encode_cursor(Position(page[-1].created_at, page[-1].id))
        if len(found) > PAGE_SIZE
        else None
    )
    counts = await documents.status_counts(DocumentFilter())
    return render(
        request,
        "review.html",
        page_context(
            signed_in,
            section="review",
            rows=await load_rows(documents, page),
            waiting=counts.get(DocumentStatus.NEEDS_REVIEW, 0),
            next_cursor=next_cursor,
            first_page=after is None,
        ),
    )


def _done(document_id: uuid.UUID, what: str) -> RedirectResponse:
    return RedirectResponse(
        f"/app/documents/{document_id}?done={what}", status_code=status.HTTP_303_SEE_OTHER
    )


def _not_found(exc: DocumentNotFoundError) -> NoReturn:
    raise HTTPException(
        status.HTTP_404_NOT_FOUND, detail="There is no such document here."
    ) from exc


def _too_late(exc: NotInReviewError) -> Notice:
    """The 409: someone decided first, or the page was old."""
    now = STATUS_LABELS[exc.status].lower()
    return Notice("bad", f"Not saved: this document is {now} now, so it is no longer in review.")


async def _text(request: Request, name: str) -> str:
    value = (await request.form()).get(name)
    return value.strip()[:MAX_TEXT] if isinstance(value, str) else ""


@router.post("/documents/{document_id}/corrections", response_model=None)
async def correct(
    request: Request,
    document_id: uuid.UUID,
    signed_in: AdminUser,
    session: SessionDep,
    storage: StorageDep,
    settings: AppSettings,
    today: Today,
) -> Response:
    """Save the header fields as typed; the checks and routing run again."""
    form = await request.form()
    values = {
        name: value.strip() if isinstance(value := form.get(name), str) else ""
        for name, _ in FIELDS
    }
    try:
        changes = Invoice.model_validate({name: value or None for name, value in values.items()})
    except ValidationError as exc:
        errors = {
            str(error["loc"][0]): f"Not a valid {FIELD_LABELS[str(error['loc'][0])].lower()}."
            for error in exc.errors()
            if error["loc"] and str(error["loc"][0]) in FIELD_LABELS
        }
        return await render_document(
            request,
            signed_in,
            session,
            storage,
            settings,
            document_id,
            notice=Notice("bad", "Not saved: some fields are not valid."),
            form=CorrectionForm(values, errors),
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
        )
    try:
        await correct_document(
            session,
            tenant_id=signed_in.principal.tenant_id,
            document_id=document_id,
            actor_id=signed_in.principal.user_id,
            changes=changes,
            settings=settings.check_settings(),
            today=today,
        )
    except DocumentNotFoundError as exc:
        _not_found(exc)
    except NotInReviewError as exc:
        return await render_document(
            request,
            signed_in,
            session,
            storage,
            settings,
            document_id,
            notice=_too_late(exc),
            status_code=status.HTTP_409_CONFLICT,
        )
    except NothingToCorrectError:
        return await render_document(
            request,
            signed_in,
            session,
            storage,
            settings,
            document_id,
            notice=Notice("warn", "Nothing was saved: no field changed."),
            form=CorrectionForm(values, {}),
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
        )
    return _done(document_id, "corrected")


@router.post("/documents/{document_id}/approve", response_model=None)
async def approve(
    request: Request,
    document_id: uuid.UUID,
    signed_in: AdminUser,
    session: SessionDep,
    storage: StorageDep,
    settings: AppSettings,
) -> Response:
    comment = await _text(request, "comment")
    try:
        await approve_document(
            session,
            tenant_id=signed_in.principal.tenant_id,
            document_id=document_id,
            actor_id=signed_in.principal.user_id,
            comment=comment or None,
        )
    except ReviewError as exc:
        return await _review_failed(
            request, signed_in, session, storage, settings, document_id, exc
        )
    return _done(document_id, "approved")


@router.post("/documents/{document_id}/reject", response_model=None)
async def reject(
    request: Request,
    document_id: uuid.UUID,
    signed_in: AdminUser,
    session: SessionDep,
    storage: StorageDep,
    settings: AppSettings,
) -> Response:
    reason = await _text(request, "reason")
    if not reason:
        return await render_document(
            request,
            signed_in,
            session,
            storage,
            settings,
            document_id,
            notice=Notice("bad", "Not rejected: write the reason for the supplier or the team."),
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
        )
    try:
        await reject_document(
            session,
            tenant_id=signed_in.principal.tenant_id,
            document_id=document_id,
            actor_id=signed_in.principal.user_id,
            reason=reason,
        )
    except ReviewError as exc:
        return await _review_failed(
            request, signed_in, session, storage, settings, document_id, exc
        )
    return _done(document_id, "rejected")


async def _review_failed(
    request: Request,
    signed_in: AdminUser,
    session: SessionDep,
    storage: StorageDep,
    settings: AppSettings,
    document_id: uuid.UUID,
    exc: ReviewError,
) -> HTMLResponse:
    if isinstance(exc, NotInReviewError):
        return await render_document(
            request,
            signed_in,
            session,
            storage,
            settings,
            document_id,
            notice=_too_late(exc),
            status_code=status.HTTP_409_CONFLICT,
        )
    if isinstance(exc, DocumentNotFoundError):
        _not_found(exc)
    raise exc
