"""The upload page: several PDFs at once, by picker or drag and drop, a result per file."""

import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import HTMLResponse

# request.form() gives Starlette's UploadFile (FastAPI's is a subclass of it).
from starlette.datastructures import UploadFile

from invoiceflow.api.deps import AppSettings, SessionDep, StorageDep
from invoiceflow.api.routes.documents import MULTIPART_OVERHEAD_BYTES
from invoiceflow.db.models import Document
from invoiceflow.db.repositories import DocumentRepository
from invoiceflow.demo.sandbox import SandboxLimits, upload_refusal
from invoiceflow.documents.upload import (
    UploadLimits,
    display_filename,
    upload_document,
)
from invoiceflow.guards.pdf import UploadRejectedError
from invoiceflow.storage.base import StorageError
from invoiceflow.web.app_pages import page_context
from invoiceflow.web.auth import AdminUser
from invoiceflow.web.documents import Row, load_rows
from invoiceflow.web.rendering import render

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/app", include_in_schema=False)

MAX_FILES = 10  # per upload; more is a batch job for the API


@dataclass(frozen=True)
class Refused:
    filename: str
    reason: str


@dataclass
class Outcome:
    uploaded: list[Document] = field(default_factory=list)
    already_here: list[Document] = field(default_factory=list)
    refused: list[Refused] = field(default_factory=list)
    problem: str | None = None  # about the whole upload, not one file


@dataclass(frozen=True)
class Shown:
    """An upload's outcome as the page shows it: documents as list rows."""

    uploaded: list[Row]
    already_here: list[Row]
    refused: list[Refused]
    problem: str | None


def _megabytes(size: int) -> str:
    return f"{size / (1024 * 1024):g} MB"


def _sentence(text: str) -> str:
    return text[:1].upper() + text[1:] + ("" if text.endswith(".") else ".")


async def check_upload_size(request: Request, settings: AppSettings) -> None:
    """Refuse an oversized body from its header, before anything reads it (the CSRF
    check reads the form). Each file is checked on its own later."""
    length = request.headers.get("content-length")
    limit = MAX_FILES * (settings.max_upload_bytes + MULTIPART_OVERHEAD_BYTES)
    if length is None or not length.isdigit():
        raise HTTPException(status.HTTP_411_LENGTH_REQUIRED, detail="The upload had no size.")
    if int(length) > limit:
        raise HTTPException(
            status.HTTP_413_CONTENT_TOO_LARGE,
            detail=f"These files are too large together. Upload at most {MAX_FILES} files "
            f"of up to {_megabytes(settings.max_upload_bytes)} each.",
        )


def _context(
    signed_in: AdminUser, settings: AppSettings, outcome: Shown | None
) -> dict[str, object]:
    return page_context(
        signed_in,
        section="upload",
        outcome=outcome,
        max_files=MAX_FILES,
        max_size=_megabytes(settings.max_upload_bytes),
        max_pages=settings.max_upload_pages,
        sandbox_max_files=settings.sandbox_max_files,
    )


@router.get("/upload", response_class=HTMLResponse)
async def upload_page(
    request: Request, signed_in: AdminUser, settings: AppSettings
) -> HTMLResponse:
    return render(request, "upload.html", _context(signed_in, settings, None))


@router.post("/upload", response_class=HTMLResponse)
async def upload_files(
    request: Request,
    _size: Annotated[None, Depends(check_upload_size)],  # first: before the form is read
    signed_in: AdminUser,
    session: SessionDep,
    storage: StorageDep,
    settings: AppSettings,
) -> HTMLResponse:
    outcome = Outcome()
    form = await request.form(max_files=MAX_FILES + 1, max_fields=10)
    try:
        files = [item for item in form.getlist("files") if isinstance(item, UploadFile)]
        files = [item for item in files if item.filename]  # an empty picker sends one blank
        if not files:
            outcome.problem = "Choose at least one PDF."
        elif len(files) > MAX_FILES:
            outcome.problem = f"Upload at most {MAX_FILES} files at a time."
        elif (
            signed_in.principal.in_sandbox
            and getattr(request.state, "llm_budget", "ok") == "paused"
        ):
            # A visitor would wait until tomorrow for a result: refuse now instead.
            outcome.problem = (
                "Sandbox uploads are closed until 00:00 UTC: today's LLM budget is used up."
            )
        else:
            for file in files:
                await _upload_one(outcome, file, signed_in, session, storage, settings)
    finally:
        await form.close()

    documents = DocumentRepository(session, signed_in.principal.tenant_id)
    shown = Shown(
        uploaded=await load_rows(documents, outcome.uploaded),
        already_here=await load_rows(documents, outcome.already_here),
        refused=outcome.refused,
        problem=outcome.problem,
    )
    template = "_upload_outcome.html" if request.headers.get("HX-Request") else "upload.html"
    return render(request, template, _context(signed_in, settings, shown))


async def _upload_one(
    outcome: Outcome,
    file: UploadFile,
    signed_in: AdminUser,
    session: SessionDep,
    storage: StorageDep,
    settings: AppSettings,
) -> None:
    name = display_filename(file.filename)
    principal = signed_in.principal
    if principal.in_sandbox:
        refusal = await upload_refusal(
            session,
            principal.tenant_id,
            now=datetime.now(UTC),
            limits=SandboxLimits.from_settings(settings),
        )
        if refusal is not None:
            outcome.refused.append(Refused(name, refusal))
            return
    max_bytes = settings.max_upload_bytes
    data = await file.read(max_bytes + 1)  # one byte more tells it is too large
    if len(data) > max_bytes:
        reason = f"It is larger than {_megabytes(max_bytes)}, the limit."
        outcome.refused.append(Refused(name, reason))
        return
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
            filename=file.filename,
            limits=limits,
        )
    except UploadRejectedError as exc:
        outcome.refused.append(Refused(name, _sentence(str(exc))))
        return
    except StorageError as exc:
        logger.warning("upload failed: %s", exc)
        outcome.refused.append(Refused(name, "Storage is unavailable. Try again later."))
        return
    (outcome.uploaded if result.created else outcome.already_here).append(result.document)
