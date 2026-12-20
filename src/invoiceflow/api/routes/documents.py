"""Documents: upload, list, detail (with routing and the audit trail), download link
and export.

Every read goes through the tenant-scoped repository. Another tenant's document is a
404, never a 403, so ids do not reveal what exists.
"""

import logging
import uuid
from datetime import datetime
from decimal import Decimal
from typing import Annotated, Any, Literal

from fastapi import APIRouter, HTTPException, Query, Request, Response, status
from pydantic import AwareDatetime, BaseModel, ConfigDict, TypeAdapter, ValidationError

# request.form() gives Starlette's UploadFile (FastAPI's is a subclass of it).
from starlette.datastructures import UploadFile

from invoiceflow.api.auth import AdminUser, CurrentUser
from invoiceflow.api.deps import AppSettings, SessionDep, StorageDep
from invoiceflow.api.pagination import InvalidCursorError, decode_cursor, encode_cursor
from invoiceflow.checks import CheckName, CheckReport
from invoiceflow.db.models import (
    AuditEvent,
    Document,
    DocumentStatus,
    Extraction,
    ExtractionSource,
    Job,
)
from invoiceflow.db.repositories import DocumentFilter, DocumentRepository, Position
from invoiceflow.documents.export import (
    TooManyToExportError,
    collect_rows,
    stored_checks,
    stored_invoice,
    to_csv,
)
from invoiceflow.documents.upload import UploadLimits, upload_document
from invoiceflow.extraction.schema import Invoice
from invoiceflow.guards.pdf import (
    EmptyFileError,
    FileTooLargeError,
    NotAPdfError,
    TooManyPagesError,
    UnreadablePdfError,
    UploadRejectedError,
)
from invoiceflow.review import Routing
from invoiceflow.storage.base import StorageError

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/documents", tags=["documents"])

# Room for the multipart boundaries and part headers around the file itself.
MULTIPART_OVERHEAD_BYTES = 64 * 1024
READ_CHUNK_BYTES = 64 * 1024

_REJECTION_STATUS: dict[type[UploadRejectedError], int] = {
    EmptyFileError: status.HTTP_422_UNPROCESSABLE_CONTENT,
    FileTooLargeError: status.HTTP_413_CONTENT_TOO_LARGE,
    NotAPdfError: status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
    UnreadablePdfError: status.HTTP_422_UNPROCESSABLE_CONTENT,
    TooManyPagesError: status.HTTP_422_UNPROCESSABLE_CONTENT,
}

# The form is read by hand (to check its size first), so describe it for /docs.
_UPLOAD_FORM: dict[str, Any] = {
    "requestBody": {
        "required": True,
        "content": {
            "multipart/form-data": {
                "schema": {
                    "type": "object",
                    "required": ["file"],
                    "properties": {"file": {"type": "string", "format": "binary"}},
                }
            }
        },
    }
}


class DocumentSummary(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    status: DocumentStatus
    original_filename: str
    size_bytes: int
    pages: int
    created_at: datetime
    updated_at: datetime


class DocumentOut(DocumentSummary):
    file_sha256: str


class DocumentPage(BaseModel):
    items: list[DocumentSummary]
    next_cursor: str | None  # pass as `cursor` for the next page; null on the last page


class ExtractionOut(BaseModel):
    # `model`: the LLM read the PDF. `review`: a reviewer corrected the invoice; the
    # LLM fields below are then empty.
    source: ExtractionSource
    invoice: Invoice | None  # null when extraction failed; see `error`
    error: str | None
    problems: list[str]
    model: str
    prompt_id: str
    attempts: int
    input_tokens: int
    output_tokens: int
    cost_usd: Decimal | None  # null when the model has no price
    latency_ms: float
    created_at: datetime

    @classmethod
    def of(cls, extraction: Extraction) -> "ExtractionOut":
        return cls(
            source=ExtractionSource(extraction.source),
            invoice=stored_invoice(extraction),
            error=extraction.error,
            problems=extraction.problems,
            model=extraction.model,
            prompt_id=extraction.prompt_id,
            attempts=extraction.attempts,
            input_tokens=extraction.input_tokens,
            output_tokens=extraction.output_tokens,
            cost_usd=extraction.cost_usd,
            latency_ms=extraction.latency_ms,
            created_at=extraction.created_at,
        )


class JobOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    status: str
    attempts: int
    max_attempts: int
    last_error: str | None
    run_after: datetime
    updated_at: datetime


class AuditEventOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    action: str
    status_before: DocumentStatus | None  # null for the upload
    status_after: DocumentStatus
    actor_id: uuid.UUID | None  # the user; null for the worker
    details: dict[str, Any]
    created_at: datetime


class DocumentDetail(DocumentOut):
    extraction: ExtractionOut | None  # the latest processing run or correction, if any
    job: JobOut | None
    # Business check results of the latest extraction; null while there is none, or
    # when extraction failed.
    checks: CheckReport | None
    # Why the document was auto-approved or sent to review, from the latest extraction.
    routing: Routing | None
    audit: list[AuditEventOut]  # every change to the document, oldest first


class DownloadOut(BaseModel):
    url: str
    expires_in: int  # seconds


class ExportItem(BaseModel):
    id: uuid.UUID
    status: DocumentStatus
    original_filename: str
    created_at: datetime
    invoice: Invoice | None
    failed_checks: list[CheckName] | None  # null when there are no check results


_EXPORT_JSON = TypeAdapter(list[ExportItem])


def _reject(code: int, detail: str) -> HTTPException:
    return HTTPException(code, detail=detail)


async def _read_limited(upload: UploadFile, max_bytes: int) -> bytes:
    """Read the file in chunks and stop as soon as it is over the limit."""
    chunks: list[bytes] = []
    size = 0
    while chunk := await upload.read(READ_CHUNK_BYTES):
        size += len(chunk)
        if size > max_bytes:
            raise _reject(
                status.HTTP_413_CONTENT_TOO_LARGE, f"the file is larger than {max_bytes} bytes"
            )
        chunks.append(chunk)
    return b"".join(chunks)


@router.post(
    "",
    status_code=status.HTTP_201_CREATED,
    openapi_extra=_UPLOAD_FORM,
    responses={
        200: {"description": "This tenant already has the file: the existing document"},
        411: {"description": "No Content-Length header"},
        413: {"description": "File larger than MAX_UPLOAD_BYTES"},
        415: {"description": "Not a PDF"},
        422: {"description": "Empty, unreadable or encrypted PDF, or too many pages"},
        503: {"description": "Storage unavailable"},
    },
)
async def upload(
    request: Request,
    response: Response,
    principal: AdminUser,
    session: SessionDep,
    storage: StorageDep,
    settings: AppSettings,
) -> DocumentOut:
    """Upload a PDF (form field `file`) and queue it for extraction.

    Uploading a file this tenant already has returns the existing document with 200.
    """
    max_bytes = settings.max_upload_bytes
    # Refuse an oversized body from its header, before reading any of it.
    length = request.headers.get("content-length")
    if length is None:
        raise _reject(status.HTTP_411_LENGTH_REQUIRED, "Content-Length is required")
    if not length.isdigit():
        raise _reject(status.HTTP_400_BAD_REQUEST, "invalid Content-Length")
    if int(length) > max_bytes + MULTIPART_OVERHEAD_BYTES:
        raise _reject(
            status.HTTP_413_CONTENT_TOO_LARGE, f"the file is larger than {max_bytes} bytes"
        )

    form = await request.form(max_files=1, max_fields=10)
    try:
        file = form.get("file")
        if not isinstance(file, UploadFile):
            raise _reject(
                status.HTTP_422_UNPROCESSABLE_CONTENT,
                "send the PDF as multipart/form-data in a field named 'file'",
            )
        data = await _read_limited(file, max_bytes)
        filename = file.filename
    finally:
        await form.close()

    limits = UploadLimits(
        max_bytes=max_bytes,
        max_pages=settings.max_upload_pages,
        job_max_attempts=settings.job_max_attempts,
    )
    try:
        result = await upload_document(
            session,
            storage,
            tenant_id=principal.tenant_id,
            user_id=principal.user_id,
            data=data,
            filename=filename,
            limits=limits,
        )
    except UploadRejectedError as exc:
        raise _reject(_REJECTION_STATUS[type(exc)], str(exc)) from exc
    except StorageError as exc:
        logger.warning("upload failed: %s", exc)
        raise _reject(
            status.HTTP_503_SERVICE_UNAVAILABLE, "storage is unavailable; try again later"
        ) from exc

    if result.created:
        response.headers["Location"] = f"/documents/{result.document.id}"
    else:
        response.status_code = status.HTTP_200_OK
    return DocumentOut.model_validate(result.document)


# Reads ------------------------------------------------------------------------------------

CreatedFrom = Annotated[
    AwareDatetime | None, Query(description="Uploaded at or after (with timezone, e.g. ...Z)")
]
CreatedTo = Annotated[AwareDatetime | None, Query(description="Uploaded before (with timezone)")]


def _not_found() -> HTTPException:
    return HTTPException(status.HTTP_404_NOT_FOUND, detail="document not found")


@router.get("")
async def list_documents(
    principal: CurrentUser,
    session: SessionDep,
    status_: Annotated[DocumentStatus | None, Query(alias="status")] = None,
    created_from: CreatedFrom = None,
    created_to: CreatedTo = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    cursor: Annotated[str | None, Query(description="next_cursor of the previous page")] = None,
) -> DocumentPage:
    """This tenant's documents, newest first, a page at a time."""
    try:
        after = decode_cursor(cursor) if cursor else None
    except InvalidCursorError as exc:
        raise _reject(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
    documents = DocumentRepository(session, principal.tenant_id)
    filters = DocumentFilter(status=status_, created_from=created_from, created_to=created_to)
    # One extra row tells whether another page follows.
    rows = await documents.list_page(filters, after=after, limit=limit + 1)
    page = rows[:limit]
    next_cursor = None
    if len(rows) > limit:
        next_cursor = encode_cursor(Position(page[-1].created_at, page[-1].id))
    return DocumentPage(
        items=[DocumentSummary.model_validate(doc) for doc in page], next_cursor=next_cursor
    )


@router.get(
    "/export",
    response_model=list[ExportItem],
    responses={
        200: {
            "description": "JSON: documents with their invoice. CSV: one row per document.",
            "content": {"text/csv": {}},
        },
        422: {"description": "Too many documents match; narrow the filters"},
    },
)
async def export_documents(
    principal: CurrentUser,
    session: SessionDep,
    settings: AppSettings,
    export_format: Annotated[Literal["json", "csv"], Query(alias="format")] = "json",
    status_: Annotated[DocumentStatus | None, Query(alias="status")] = None,
    created_from: CreatedFrom = None,
    created_to: CreatedTo = None,
) -> Response:
    """All matching documents with their latest extracted invoice, newest first."""
    documents = DocumentRepository(session, principal.tenant_id)
    filters = DocumentFilter(status=status_, created_from=created_from, created_to=created_to)
    try:
        rows = await collect_rows(documents, filters, max_documents=settings.export_max_documents)
    except TooManyToExportError as exc:
        raise _reject(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc

    if export_format == "csv":
        return Response(
            content=to_csv(rows),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="documents.csv"'},
        )
    items = [
        ExportItem(
            id=row.document.id,
            status=DocumentStatus(row.document.status),
            original_filename=row.document.original_filename,
            created_at=row.document.created_at,
            invoice=row.invoice,
            failed_checks=row.checks.failed() if row.checks else None,
        )
        for row in rows
    ]
    return Response(
        content=_EXPORT_JSON.dump_json(items),
        media_type="application/json",
        headers={"Content-Disposition": 'attachment; filename="documents.json"'},
    )


@router.get("/{document_id}", responses={404: {"description": "No such document"}})
async def get_document(
    document_id: uuid.UUID, principal: CurrentUser, session: SessionDep
) -> DocumentDetail:
    """One document with its latest extraction, its job, routing and audit trail."""
    detail = await load_detail(DocumentRepository(session, principal.tenant_id), document_id)
    if detail is None:
        raise _not_found()
    return detail


async def load_detail(
    documents: DocumentRepository, document_id: uuid.UUID
) -> DocumentDetail | None:
    document = await documents.get(document_id)
    if document is None:
        return None
    extraction = (await documents.latest_extractions([document.id])).get(document.id)
    job = (await documents.latest_jobs([document.id])).get(document.id)
    events = await documents.events(document.id)
    return _detail(document, extraction, job, events)


def _detail(
    document: Document, extraction: Extraction | None, job: Job | None, events: list[AuditEvent]
) -> DocumentDetail:
    base = DocumentOut.model_validate(document)
    return DocumentDetail(
        **base.model_dump(),
        extraction=ExtractionOut.of(extraction) if extraction else None,
        job=JobOut.model_validate(job) if job else None,
        checks=stored_checks(extraction),
        routing=stored_routing(extraction),
        audit=[AuditEventOut.model_validate(event) for event in events],
    )


def stored_routing(extraction: Extraction | None) -> Routing | None:
    """The routing stored with an extraction, or None (none yet, or it no longer parses)."""
    if extraction is None or extraction.routing is None:
        return None
    try:
        return Routing.model_validate(extraction.routing)
    except ValidationError:
        return None


@router.get("/{document_id}/file", responses={404: {"description": "No such document"}})
async def download_link(
    document_id: uuid.UUID,
    principal: CurrentUser,
    session: SessionDep,
    storage: StorageDep,
    settings: AppSettings,
) -> DownloadOut:
    """A short-lived link to the original PDF. Open it without the API key."""
    document = await DocumentRepository(session, principal.tenant_id).get(document_id)
    if document is None:
        raise _not_found()
    expires_in = settings.download_url_seconds
    url = await storage.presigned_url(document.storage_key, expires_in=expires_in)
    return DownloadOut(url=url, expires_in=expires_in)
