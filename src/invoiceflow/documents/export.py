"""Export documents with their extracted invoice, as JSON-ready rows or CSV.

CSV opens in spreadsheets, which run a cell that starts with `=`, `+`, `-` or `@` as a
formula. Text from an invoice is untrusted (anyone can print `=HYPERLINK(...)` as a
supplier name), so such cells are prefixed with `'` and shown as text. Plain numbers
such as `-12.50` are left as they are.
"""

import csv
import io
import re
import uuid
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal

from pydantic import BaseModel, TypeAdapter, ValidationError

from invoiceflow.checks import CheckName, CheckReport
from invoiceflow.db.models import Document, DocumentStatus, Extraction
from invoiceflow.db.repositories import DocumentFilter, DocumentRepository, Position
from invoiceflow.extraction.schema import Invoice

BATCH_SIZE = 500

CSV_COLUMNS = (
    "document_id",
    "status",
    "original_filename",
    "uploaded_at",
    "supplier_name",
    "supplier_tax_id",
    "invoice_number",
    "invoice_date",
    "due_date",
    "currency",
    "po_number",
    "subtotal",
    "tax",
    "total",
    "line_items",
    "failed_checks",
)

_FORMULA_START = ("=", "+", "-", "@", "\t", "\r")
_PLAIN_NUMBER = re.compile(r"-?\d+(\.\d+)?")


class TooManyToExportError(ValueError):
    pass


@dataclass(frozen=True)
class ExportRow:
    document: Document
    invoice: Invoice | None
    checks: CheckReport | None = None


def stored_invoice(extraction: Extraction | None) -> Invoice | None:
    """The invoice an extraction stored, or None if there is none (or it no longer parses)."""
    if extraction is None or extraction.invoice is None:
        return None
    try:
        return Invoice.model_validate(extraction.invoice)
    except ValidationError:
        return None


def stored_checks(extraction: Extraction | None) -> CheckReport | None:
    """The check results stored with an extraction, or None (no extraction, it failed,
    or the stored results no longer parse)."""
    if extraction is None or extraction.checks is None:
        return None
    try:
        return CheckReport.model_validate(extraction.checks)
    except ValidationError:
        return None


async def collect_rows(
    documents: DocumentRepository, filters: DocumentFilter, *, max_documents: int
) -> list[ExportRow]:
    """All matching documents, newest first, in batches. Refuses more than `max_documents`."""
    rows: list[ExportRow] = []
    after: Position | None = None
    while True:
        batch = await documents.list_page(filters, after=after, limit=BATCH_SIZE)
        if not batch:
            return rows
        if len(rows) + len(batch) > max_documents:
            raise TooManyToExportError(
                f"more than {max_documents} documents match; narrow the filters"
            )
        extractions = await documents.latest_extractions([doc.id for doc in batch])
        rows.extend(
            ExportRow(
                doc,
                stored_invoice(extractions.get(doc.id)),
                stored_checks(extractions.get(doc.id)),
            )
            for doc in batch
        )
        after = Position(batch[-1].created_at, batch[-1].id)


def safe_cell(value: str) -> str:
    """Make a cell spreadsheets show as text, never run as a formula."""
    if value.startswith(_FORMULA_START) and not _PLAIN_NUMBER.fullmatch(value):
        return "'" + value
    return value


def _text(value: str | date | datetime | Decimal | int | None) -> str:
    if value is None:
        return ""
    if isinstance(value, datetime | date):
        return value.isoformat()
    return str(value)


def _csv_values(row: ExportRow) -> list[str | date | datetime | Decimal | int | None]:
    doc, invoice = row.document, row.invoice
    values: list[str | date | datetime | Decimal | int | None] = [
        str(doc.id),
        doc.status,
        doc.original_filename,
        doc.created_at,
    ]
    if invoice is None:
        return values + [None] * (len(CSV_COLUMNS) - len(values))
    header_fields = [getattr(invoice, name) for name in CSV_COLUMNS[4:-2]]
    failed = " ".join(row.checks.failed()) if row.checks else None
    return [*values, *header_fields, len(invoice.line_items), failed]


def to_csv(rows: list[ExportRow]) -> str:
    """One row per document: the invoice header fields, the line-item count, and the
    names of the failed checks separated by spaces (empty when none failed)."""
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(CSV_COLUMNS)
    for row in rows:
        writer.writerow([safe_cell(_text(value)) for value in _csv_values(row)])
    return out.getvalue()


class ExportItem(BaseModel):
    """One document in a JSON export."""

    id: uuid.UUID
    status: DocumentStatus
    original_filename: str
    created_at: datetime
    invoice: Invoice | None
    failed_checks: list[CheckName] | None  # null when there are no check results


_EXPORT_JSON = TypeAdapter(list[ExportItem])


def to_json(rows: list[ExportRow]) -> bytes:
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
    return _EXPORT_JSON.dump_json(items)
