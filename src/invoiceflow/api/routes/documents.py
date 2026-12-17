"""Documents: upload (read endpoints and export follow)."""

import logging
import uuid
from datetime import datetime
from typing import Any

from fastapi import APIRouter, HTTPException, Request, Response, status
from pydantic import BaseModel, ConfigDict

# request.form() gives Starlette's UploadFile (FastAPI's is a subclass of it).
from starlette.datastructures import UploadFile

from invoiceflow.api.auth import AdminUser
from invoiceflow.api.deps import AppSettings, SessionDep, StorageDep
from invoiceflow.documents.upload import UploadLimits, upload_document
from invoiceflow.guards.pdf import (
    EmptyFileError,
    FileTooLargeError,
    NotAPdfError,
    TooManyPagesError,
    UnreadablePdfError,
    UploadRejectedError,
)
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


class DocumentOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    status: str
    original_filename: str
    size_bytes: int
    pages: int
    file_sha256: str
    created_at: datetime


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
