"""Review actions on a document in `needs_review`: correct fields, approve, reject.

Each action runs in one transaction with its audit event. The document row is locked
first (`change_status`), so two reviewers acting at once are applied one after the other
and the second sees the first one's result.

A correction never changes the model's extraction. It saves the corrected invoice as a
new extraction (`source = review`), runs the checks and the routing rules on it again,
and stores one `corrections` row per changed field. The document stays in review until
someone approves or rejects it.
"""

import uuid
from datetime import date
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from invoiceflow.checks import CheckSettings
from invoiceflow.db.models import (
    AuditAction,
    Correction,
    DocumentStatus,
    Extraction,
    ExtractionSource,
)
from invoiceflow.db.repositories import DocumentRepository
from invoiceflow.documents.checking import check_invoice
from invoiceflow.documents.export import stored_checks, stored_invoice
from invoiceflow.extraction.schema import Invoice
from invoiceflow.review import route_document

# What a review extraction records in the columns that describe an LLM run.
REVIEW_MODEL = "reviewer"
REVIEW_PROMPT = "review"

_IN_REVIEW = {DocumentStatus.NEEDS_REVIEW}


class ReviewError(Exception):
    pass


class DocumentNotFoundError(ReviewError):
    pass


class NotInReviewError(ReviewError):
    def __init__(self, status: DocumentStatus) -> None:
        super().__init__(f"the document is {status}, not needs_review")
        self.status = status


class NothingToCorrectError(ReviewError):
    pass


async def correct_document(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    document_id: uuid.UUID,
    actor_id: uuid.UUID,
    changes: Invoice,
    settings: CheckSettings,
    today: date,
) -> Extraction:
    """Apply the fields set in `changes` to the latest invoice and re-check it.

    Only the fields the client sent count (`changes.model_fields_set`); `line_items`,
    if sent, replaces the whole list. Raises `NothingToCorrectError` when no value
    actually changes. Commits.
    """
    documents = DocumentRepository(session, tenant_id)
    await _lock_in_review(documents, document_id)
    latest = (await documents.latest_extractions([document_id])).get(document_id)
    # After an invalid answer there is no invoice yet: the reviewer types it in.
    before = stored_invoice(latest) or Invoice()
    sent = {name: getattr(changes, name) for name in changes.model_fields_set}
    after = Invoice.model_validate({**before.model_dump(), **sent})

    old_json, new_json = before.model_dump(mode="json"), after.model_dump(mode="json")
    changed = [name for name in Invoice.model_fields if old_json[name] != new_json[name]]
    if not changed:
        raise NothingToCorrectError("no field changes its value")

    checked = await check_invoice(
        session,
        tenant_id=tenant_id,
        document_id=document_id,
        invoice=after,
        settings=settings,
        today=today,
    )
    routing = route_document(checked.report, supplier_seen=checked.supplier_seen)
    extraction = Extraction(
        id=uuid.uuid4(),
        tenant_id=tenant_id,
        document_id=document_id,
        source=ExtractionSource.REVIEW,
        invoice=new_json,
        error=None,
        problems=[],
        model=REVIEW_MODEL,
        prompt_id=REVIEW_PROMPT,
        attempts=0,
        input_tokens=0,
        output_tokens=0,
        cost_usd=None,
        latency_ms=0.0,
        checks=checked.report.model_dump(mode="json"),
        routing=routing.model_dump(mode="json"),
        supplier_key=checked.keys.supplier_key,
        invoice_number_key=checked.keys.invoice_number_key,
        total=checked.keys.total,
        invoice_date=checked.keys.invoice_date,
    )
    documents.add_extraction(extraction)
    await session.flush()  # the corrections point at it
    for name in changed:
        documents.add_correction(
            Correction(
                tenant_id=tenant_id,
                document_id=document_id,
                extraction_id=extraction.id,
                actor_id=actor_id,
                field=name,
                old_value=old_json[name],
                new_value=new_json[name],
            )
        )
    documents.add_event(
        document_id,
        AuditAction.CORRECTED,
        status_before=DocumentStatus.NEEDS_REVIEW,
        status_after=DocumentStatus.NEEDS_REVIEW,
        actor_id=actor_id,
        details={
            "extraction_id": str(extraction.id),
            "changes": [
                {"field": name, "old": old_json[name], "new": new_json[name]} for name in changed
            ],
            "failed_checks": [str(name) for name in checked.report.failed()],
        },
    )
    await session.commit()
    return extraction


async def approve_document(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    document_id: uuid.UUID,
    actor_id: uuid.UUID,
    comment: str | None = None,
) -> None:
    """Approve, also while checks fail (a person may know better); the audit event
    records which checks were failing. Commits."""
    await _decide(
        session,
        tenant_id=tenant_id,
        document_id=document_id,
        actor_id=actor_id,
        decision=DocumentStatus.APPROVED,
        details={"comment": comment} if comment else {},
    )


async def reject_document(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    document_id: uuid.UUID,
    actor_id: uuid.UUID,
    reason: str,
) -> None:
    """Reject, with the reason a person gives. Commits."""
    await _decide(
        session,
        tenant_id=tenant_id,
        document_id=document_id,
        actor_id=actor_id,
        decision=DocumentStatus.REJECTED,
        details={"reason": reason},
    )


async def _decide(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    document_id: uuid.UUID,
    actor_id: uuid.UUID,
    decision: DocumentStatus,
    details: dict[str, Any],
) -> None:
    documents = DocumentRepository(session, tenant_id)
    await _lock_in_review(documents, document_id)  # before reading what is decided on
    latest = (await documents.latest_extractions([document_id])).get(document_id)
    checks = stored_checks(latest)
    failing = [str(name) for name in checks.failed()] if checks else []
    action = AuditAction.APPROVED if decision is DocumentStatus.APPROVED else AuditAction.REJECTED
    await documents.change_status(
        document_id,
        decision,
        action=action,
        actor_id=actor_id,
        details={**details, "failed_checks": failing},
        only_from=_IN_REVIEW,
    )
    await session.commit()


async def _lock_in_review(documents: DocumentRepository, document_id: uuid.UUID) -> None:
    """Lock the document row until the transaction ends; it must be in review.

    A second reviewer waits here for the first one's transaction, then sees its result.
    """
    status = await documents.lock(document_id)
    if status is None:
        raise DocumentNotFoundError("document not found")
    if status is not DocumentStatus.NEEDS_REVIEW:
        raise NotInReviewError(status)
