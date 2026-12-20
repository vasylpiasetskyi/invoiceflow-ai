"""Upload a PDF: guards, idempotency by file hash, storage, then one DB transaction.

Order and failure handling:
1. Guards (size, type, readable, pages). Nothing is stored for a refused file.
2. SHA-256 of the file. If this tenant already has it, that document is returned.
3. The file goes to storage under a random key.
4. The document row and its extract job are inserted in one transaction.
   If that fails, the stored object is deleted. If it failed because a concurrent
   upload of the same file won the race, the winner's document is returned.
If the process dies between 3 and 4, the object has no row: `invoiceflow cleanup-orphans`
removes such objects later.
"""

import asyncio
import hashlib
import logging
import unicodedata
import uuid
from dataclasses import dataclass
from pathlib import PurePosixPath, PureWindowsPath

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from invoiceflow.db.models import AuditAction, Document, DocumentStatus
from invoiceflow.db.repositories import DocumentRepository
from invoiceflow.guards.pdf import check_pdf
from invoiceflow.storage.base import Storage, StorageError, new_document_key

logger = logging.getLogger(__name__)

PDF_CONTENT_TYPE = "application/pdf"
DEFAULT_FILENAME = "upload.pdf"
MAX_FILENAME_LENGTH = 255


@dataclass(frozen=True)
class UploadLimits:
    max_bytes: int
    max_pages: int
    job_max_attempts: int


@dataclass(frozen=True)
class UploadResult:
    document: Document
    created: bool  # False: the tenant already had this file


def display_filename(raw: str | None) -> str:
    """A file name safe to store and show: base name only, no control characters.

    It is for display only; storage keys never use it.
    """
    name = PureWindowsPath(PurePosixPath(raw or "").name).name
    name = "".join(ch for ch in name if unicodedata.category(ch)[0] != "C").strip()
    if not name.strip("."):  # "", "." and ".." are not names
        return DEFAULT_FILENAME
    return name[:MAX_FILENAME_LENGTH]


async def upload_document(
    session: AsyncSession,
    storage: Storage,
    *,
    tenant_id: uuid.UUID,
    user_id: uuid.UUID | None,
    data: bytes,
    filename: str | None,
    limits: UploadLimits,
    enqueue: bool = True,
) -> UploadResult:
    """Store a new document and queue its extraction, or return the existing one.

    `enqueue=False` stores the document without a job, for a caller that stores the
    extraction itself (the demo seed); the document stays `queued` until it does.

    Raises `UploadRejectedError` for a file that breaks a guard and `StorageError`
    when storage fails.
    """
    # Parsing and hashing a few MB is CPU work: keep it off the event loop.
    pages, file_sha256 = await asyncio.to_thread(_check_and_hash, data, limits)
    documents = DocumentRepository(session, tenant_id)

    existing = await documents.by_sha256(file_sha256)
    if existing is not None:
        return UploadResult(existing, created=False)

    key = new_document_key(tenant_id)
    await storage.put(key, data, content_type=PDF_CONTENT_TYPE)
    document = Document(
        id=uuid.uuid4(),
        tenant_id=tenant_id,
        status=DocumentStatus.QUEUED,
        file_sha256=file_sha256,
        storage_key=key,
        original_filename=display_filename(filename),
        size_bytes=len(data),
        pages=pages,
        uploaded_by=user_id,
    )
    try:
        if enqueue:
            await documents.add_with_extract_job(document, max_attempts=limits.job_max_attempts)
        else:
            await documents.add(document)
        documents.add_event(
            document.id,
            AuditAction.UPLOADED,
            status_before=None,
            status_after=DocumentStatus.QUEUED,
            actor_id=user_id,
            details={"filename": document.original_filename, "file_sha256": file_sha256},
        )
        await session.commit()
    except IntegrityError:
        await session.rollback()
        await _delete_quietly(storage, key)
        winner = await documents.by_sha256(file_sha256)
        if winner is None:
            raise
        return UploadResult(winner, created=False)
    except Exception:
        await session.rollback()
        await _delete_quietly(storage, key)
        raise
    return UploadResult(document, created=True)


def _check_and_hash(data: bytes, limits: UploadLimits) -> tuple[int, str]:
    pages = check_pdf(data, max_bytes=limits.max_bytes, max_pages=limits.max_pages)
    return pages, hashlib.sha256(data).hexdigest()


async def _delete_quietly(storage: Storage, key: str) -> None:
    """Remove an object no row will point to. If this fails, cleanup-orphans gets it."""
    try:
        await storage.delete(key)
    except StorageError:
        logger.warning("could not delete orphan object %s; cleanup-orphans will", key)
