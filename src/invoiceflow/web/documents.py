"""The document list: filters, pages, live status, export."""

import uuid
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Annotated, Literal
from urllib.parse import urlencode

from fastapi import APIRouter, HTTPException, Query, Request, status
from fastapi.responses import HTMLResponse, Response
from pydantic import ValidationError

from invoiceflow.api.deps import AppSettings, SessionDep
from invoiceflow.api.pagination import InvalidCursorError, decode_cursor, encode_cursor
from invoiceflow.checks import CheckName
from invoiceflow.db.models import Document, DocumentStatus, Extraction
from invoiceflow.db.repositories import DocumentFilter, DocumentRepository, Position
from invoiceflow.documents.export import (
    TooManyToExportError,
    collect_rows,
    stored_invoice,
    to_csv,
    to_json,
)
from invoiceflow.extraction.schema import Invoice
from invoiceflow.review import ReasonCode, Routing
from invoiceflow.web.app_pages import page_context
from invoiceflow.web.auth import CurrentUser
from invoiceflow.web.rendering import render

router = APIRouter(prefix="/app", include_in_schema=False)

PAGE_SIZE = 25
# While a document is in one of these, its row asks for its own update every few seconds.
IN_PROGRESS = frozenset({DocumentStatus.QUEUED, DocumentStatus.PROCESSING})
# Tab order: what needs a person first.
STATUS_ORDER = (
    DocumentStatus.NEEDS_REVIEW,
    DocumentStatus.AUTO_APPROVED,
    DocumentStatus.APPROVED,
    DocumentStatus.REJECTED,
    DocumentStatus.FAILED,
    DocumentStatus.PROCESSING,
    DocumentStatus.QUEUED,
)
CHECK_LABELS = {
    CheckName.REQUIRED_FIELDS: "required fields",
    CheckName.ARITHMETIC: "arithmetic",
    CheckName.DATE_SANITY: "dates",
    CheckName.PO_MATCH: "PO match",
    CheckName.DUPLICATE: "duplicate",
}
REASON_LABELS = {
    ReasonCode.NEW_SUPPLIER: "new supplier",
    ReasonCode.EXTRACTION_INVALID: "unreadable answer",
    ReasonCode.NOT_ROUTED: "not routed",
}


@dataclass(frozen=True)
class Filters:
    """The list's filters as the URL gives them. Values that do not parse are ignored."""

    status: DocumentStatus | None
    date_from: date | None
    date_to: date | None  # inclusive: the whole day

    @classmethod
    def parse(cls, status: str | None, date_from: str | None, date_to: str | None) -> "Filters":
        return cls(
            status=DocumentStatus(status) if status and status in DocumentStatus else None,
            date_from=_date(date_from),
            date_to=_date(date_to),
        )

    def repository_filter(self) -> DocumentFilter:
        start = datetime.combine(self.date_from, time(), UTC) if self.date_from else None
        end = (
            datetime.combine(self.date_to + timedelta(days=1), time(), UTC)
            if self.date_to
            else None
        )
        return DocumentFilter(status=self.status, created_from=start, created_to=end)

    def query(self, **changes: str | None) -> str:
        """This filter's query string, with some values changed (None drops one)."""
        values: dict[str, str | None] = {
            "status": self.status.value if self.status else None,
            "from": self.date_from.isoformat() if self.date_from else None,
            "to": self.date_to.isoformat() if self.date_to else None,
        }
        values.update(changes)
        pairs = {key: value for key, value in values.items() if value}
        return f"?{urlencode(pairs)}" if pairs else ""

    @property
    def active(self) -> bool:
        return bool(self.status or self.date_from or self.date_to)


def _date(value: str | None) -> date | None:
    try:
        return date.fromisoformat(value) if value else None
    except ValueError:
        return None


@dataclass(frozen=True)
class Row:
    document: Document
    invoice: Invoice | None
    reasons: list[str]  # why it is in review; empty otherwise

    @property
    def polling(self) -> bool:
        return self.document.status in IN_PROGRESS


def _reasons(document: Document, extraction: Extraction | None) -> list[str]:
    if document.status != DocumentStatus.NEEDS_REVIEW or extraction is None:
        return []
    if extraction.routing is None:
        return []
    try:
        routing = Routing.model_validate(extraction.routing)
    except ValidationError:
        return []
    return [
        CHECK_LABELS[reason.check]
        if reason.check is not None
        else REASON_LABELS.get(reason.code, reason.code.value)
        for reason in routing.reasons
    ]


async def load_rows(documents: DocumentRepository, page: list[Document]) -> list[Row]:
    extractions = await documents.latest_extractions([document.id for document in page])
    return [
        Row(
            document,
            stored_invoice(extractions.get(document.id)),
            _reasons(document, extractions.get(document.id)),
        )
        for document in page
    ]


@router.get("/documents", response_class=HTMLResponse)
async def documents_page(
    request: Request,
    signed_in: CurrentUser,
    session: SessionDep,
    status_: Annotated[str | None, Query(alias="status", max_length=40)] = None,
    date_from: Annotated[str | None, Query(alias="from", max_length=40)] = None,
    date_to: Annotated[str | None, Query(alias="to", max_length=40)] = None,
    cursor: Annotated[str | None, Query(max_length=200)] = None,
) -> HTMLResponse:
    filters = Filters.parse(status_, date_from, date_to)
    documents = DocumentRepository(session, signed_in.principal.tenant_id)
    try:
        after = decode_cursor(cursor) if cursor else None
    except InvalidCursorError:
        after = None  # a broken link: start at the first page
    found = await documents.list_page(filters.repository_filter(), after=after, limit=PAGE_SIZE + 1)
    page = found[:PAGE_SIZE]
    next_cursor = (
        encode_cursor(Position(page[-1].created_at, page[-1].id))
        if len(found) > PAGE_SIZE
        else None
    )
    counts = await documents.status_counts(filters.repository_filter())
    return render(
        request,
        "documents.html",
        page_context(
            signed_in,
            section="documents",
            rows=await load_rows(documents, page),
            filters=filters,
            counts=counts,
            total=sum(counts.values()),
            tabs=[status for status in STATUS_ORDER if counts.get(status)],
            next_cursor=next_cursor,
            first_page=after is None,
        ),
    )


@router.get("/documents/{document_id}/row", response_class=HTMLResponse)
async def document_row(
    request: Request, document_id: uuid.UUID, signed_in: CurrentUser, session: SessionDep
) -> HTMLResponse:
    """One row of the list, for HTMX to swap in while the document is processed."""
    documents = DocumentRepository(session, signed_in.principal.tenant_id)
    document = await documents.get(document_id)
    if document is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND)
    [row] = await load_rows(documents, [document])
    return render(request, "_document_row.html", {"row": row})


@router.get("/export")
async def export_page(
    signed_in: CurrentUser,
    session: SessionDep,
    settings: AppSettings,
    export_format: Annotated[Literal["csv", "json"], Query(alias="format")] = "csv",
    status_: Annotated[str | None, Query(alias="status", max_length=40)] = None,
    date_from: Annotated[str | None, Query(alias="from", max_length=40)] = None,
    date_to: Annotated[str | None, Query(alias="to", max_length=40)] = None,
) -> Response:
    """The list's documents with their invoices, as the API exports them."""
    filters = Filters.parse(status_, date_from, date_to)
    documents = DocumentRepository(session, signed_in.principal.tenant_id)
    try:
        rows = await collect_rows(
            documents, filters.repository_filter(), max_documents=settings.export_max_documents
        )
    except TooManyToExportError as error:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(error)) from error
    if export_format == "csv":
        return Response(
            to_csv(rows),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="documents.csv"'},
        )
    return Response(
        to_json(rows),
        media_type="application/json",
        headers={"Content-Disposition": 'attachment; filename="documents.json"'},
    )
