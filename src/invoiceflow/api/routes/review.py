"""Review: the queue, and correct, approve or reject a document in `needs_review`.

The queue can be read by any user of the tenant; the actions need the admin role. As
everywhere, another tenant's document is a 404. An action on a document that is not in
review is a 409 that names its current status.
"""

import uuid
from datetime import datetime
from typing import Annotated, NoReturn

from fastapi import APIRouter, Body, HTTPException, Query, status
from pydantic import BaseModel, Field

from invoiceflow.api.auth import AdminUser, CurrentUser
from invoiceflow.api.deps import AppSettings, SessionDep, Today
from invoiceflow.api.pagination import InvalidCursorError, decode_cursor, encode_cursor
from invoiceflow.api.routes.documents import DocumentDetail, load_detail, stored_routing
from invoiceflow.db.models import DocumentStatus
from invoiceflow.db.repositories import DocumentRepository, Position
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
from invoiceflow.review import RoutingReason

router = APIRouter(tags=["review"])

_ACTION_RESPONSES: dict[int | str, dict[str, str]] = {
    403: {"description": "The key is not an admin's"},
    404: {"description": "No such document"},
    409: {"description": "The document is not in needs_review"},
}


class ReviewItem(BaseModel):
    id: uuid.UUID
    status: DocumentStatus
    original_filename: str
    created_at: datetime
    reasons: list[RoutingReason]  # why it needs a person


class ReviewPage(BaseModel):
    items: list[ReviewItem]
    next_cursor: str | None  # pass as `cursor` for the next page; null on the last page


class ApproveIn(BaseModel):
    comment: str | None = Field(default=None, max_length=2000)


class RejectIn(BaseModel):
    reason: str = Field(min_length=1, max_length=2000)


@router.get("/review")
async def review_queue(
    principal: CurrentUser,
    session: SessionDep,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    cursor: Annotated[str | None, Query(description="next_cursor of the previous page")] = None,
) -> ReviewPage:
    """Documents waiting for a person, oldest first, each with its reasons."""
    try:
        after = decode_cursor(cursor) if cursor else None
    except InvalidCursorError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
    documents = DocumentRepository(session, principal.tenant_id)
    rows = await documents.review_page(after=after, limit=limit + 1)
    page = rows[:limit]
    latest = await documents.latest_extractions([document.id for document in page])
    items = []
    for document in page:
        routing = stored_routing(latest.get(document.id))
        items.append(
            ReviewItem(
                id=document.id,
                status=DocumentStatus(document.status),
                original_filename=document.original_filename,
                created_at=document.created_at,
                reasons=routing.reasons if routing else [],
            )
        )
    next_cursor = None
    if len(rows) > limit:
        next_cursor = encode_cursor(Position(page[-1].created_at, page[-1].id))
    return ReviewPage(items=items, next_cursor=next_cursor)


@router.post(
    "/documents/{document_id}/corrections",
    responses={**_ACTION_RESPONSES, 422: {"description": "Invalid fields, or nothing changes"}},
)
async def correct(
    document_id: uuid.UUID,
    changes: Annotated[Invoice, Body(description="Only the fields to change")],
    principal: AdminUser,
    session: SessionDep,
    settings: AppSettings,
    today: Today,
) -> DocumentDetail:
    """Change fields of the latest invoice; the checks and routing run again on it.

    Send only the fields to change. `line_items`, if sent, replaces the whole list. The
    document stays in review until it is approved or rejected.
    """
    try:
        await correct_document(
            session,
            tenant_id=principal.tenant_id,
            document_id=document_id,
            actor_id=principal.user_id,
            changes=changes,
            settings=settings.check_settings(),
            today=today,
        )
    except ReviewError as exc:
        _raise_http(exc)
    return await _detail(session, principal.tenant_id, document_id)


@router.post("/documents/{document_id}/approve", responses=_ACTION_RESPONSES)
async def approve(
    document_id: uuid.UUID,
    principal: AdminUser,
    session: SessionDep,
    body: Annotated[ApproveIn | None, Body()] = None,
) -> DocumentDetail:
    """Approve the document, also while checks fail; the audit trail records them."""
    try:
        await approve_document(
            session,
            tenant_id=principal.tenant_id,
            document_id=document_id,
            actor_id=principal.user_id,
            comment=body.comment if body else None,
        )
    except ReviewError as exc:
        _raise_http(exc)
    return await _detail(session, principal.tenant_id, document_id)


@router.post("/documents/{document_id}/reject", responses=_ACTION_RESPONSES)
async def reject(
    document_id: uuid.UUID, body: RejectIn, principal: AdminUser, session: SessionDep
) -> DocumentDetail:
    """Reject the document with a reason."""
    try:
        await reject_document(
            session,
            tenant_id=principal.tenant_id,
            document_id=document_id,
            actor_id=principal.user_id,
            reason=body.reason,
        )
    except ReviewError as exc:
        _raise_http(exc)
    return await _detail(session, principal.tenant_id, document_id)


async def _detail(
    session: SessionDep, tenant_id: uuid.UUID, document_id: uuid.UUID
) -> DocumentDetail:
    detail = await load_detail(DocumentRepository(session, tenant_id), document_id)
    if detail is None:  # deleted in between
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="document not found")
    return detail


def _raise_http(exc: ReviewError) -> NoReturn:
    if isinstance(exc, DocumentNotFoundError):
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="document not found") from exc
    if isinstance(exc, NotInReviewError):
        raise HTTPException(status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    if isinstance(exc, NothingToCorrectError):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from exc
    raise exc
