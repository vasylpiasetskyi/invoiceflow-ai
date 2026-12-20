"""Store an extraction: check the invoice, route the document, write the audit event.

The worker calls this for every finished extraction; the demo seed calls it for the
recorded answers of an eval run, so both store exactly the same things.
"""

import uuid
from dataclasses import dataclass
from datetime import date

from sqlalchemy.ext.asyncio import AsyncSession

from invoiceflow.checks import CheckSettings
from invoiceflow.db.models import AuditAction, DocumentStatus, Extraction
from invoiceflow.db.repositories import DocumentRepository
from invoiceflow.documents.checking import check_invoice
from invoiceflow.extraction.extractor import ExtractionResult
from invoiceflow.review import Routing, route_document


@dataclass(frozen=True)
class StoredResult:
    status: DocumentStatus
    routing: Routing
    failed_checks: list[str]


async def store_result(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    document_id: uuid.UUID,
    result: ExtractionResult,
    checks: CheckSettings,
    today: date,
) -> StoredResult:
    """Check and route the invoice, store the extraction and move the document from
    `processing` to its route. The caller commits.

    The checks and the new-supplier rule run inside the caller's transaction, under
    the supplier's advisory lock (see `check_invoice`).
    """
    extraction = Extraction(
        tenant_id=tenant_id,
        document_id=document_id,
        error=result.error,
        problems=result.problems,
        model=result.model,
        prompt_id=result.prompt_id,
        attempts=result.attempts,
        input_tokens=result.usage.input_tokens,
        output_tokens=result.usage.output_tokens,
        cost_usd=result.cost_usd,
        latency_ms=result.latency_ms,
    )
    failed_checks: list[str] = []
    if result.invoice is not None:
        checked = await check_invoice(
            session,
            tenant_id=tenant_id,
            document_id=document_id,
            invoice=result.invoice,
            settings=checks,
            today=today,
        )
        extraction.invoice = result.invoice.model_dump(mode="json")
        extraction.checks = checked.report.model_dump(mode="json")
        extraction.supplier_key = checked.keys.supplier_key
        extraction.invoice_number_key = checked.keys.invoice_number_key
        extraction.total = checked.keys.total
        extraction.invoice_date = checked.keys.invoice_date
        failed_checks = [str(name) for name in checked.report.failed()]
        routing = route_document(checked.report, supplier_seen=checked.supplier_seen)
    else:
        # Still invalid after the extractor's retry: a person takes over.
        routing = route_document(None, supplier_seen=False, extraction_error=result.error)
    extraction.routing = routing.model_dump(mode="json")
    repo = DocumentRepository(session, tenant_id)
    repo.add_extraction(extraction)
    status = DocumentStatus(routing.route)
    await repo.change_status(
        document_id,
        status,
        action=AuditAction.ROUTED,
        details={"routing": extraction.routing},
    )
    return StoredResult(status=status, routing=routing, failed_checks=failed_checks)
