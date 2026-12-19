import base64
import csv
import io
import json
import uuid
from datetime import UTC, date, datetime
from decimal import Decimal

import pytest

from invoiceflow.api.pagination import InvalidCursorError, decode_cursor, encode_cursor
from invoiceflow.db.models import Document, Extraction
from invoiceflow.db.repositories import Position
from invoiceflow.documents.export import CSV_COLUMNS, ExportRow, safe_cell, stored_invoice, to_csv
from invoiceflow.extraction.schema import Invoice, LineItem

UPLOADED = datetime(2026, 12, 1, 9, 30, tzinfo=UTC)


def document(filename: str = "inv.pdf") -> Document:
    return Document(
        id=uuid.UUID(int=1),
        tenant_id=uuid.UUID(int=2),
        status="extracted",
        file_sha256="0" * 64,
        storage_key="documents/x/y",
        original_filename=filename,
        size_bytes=10,
        pages=1,
        created_at=UPLOADED,
    )


def read_csv(text: str) -> list[dict[str, str]]:
    return list(csv.DictReader(io.StringIO(text)))


@pytest.mark.parametrize(
    ("raw", "safe"),
    [
        ('=HYPERLINK("http://x")', '\'=HYPERLINK("http://x")'),
        ("+1+1", "'+1+1"),
        ("-2+3", "'-2+3"),
        ("@SUM(A1)", "'@SUM(A1)"),
        ("\t=1", "'\t=1"),
        ("-12.50", "-12.50"),  # a plain negative number stays a number
        ("-7", "-7"),
        ("ACME GmbH", "ACME GmbH"),
        ("", ""),
    ],
)
def test_safe_cell_turns_formulas_into_text(raw: str, safe: str) -> None:
    assert safe_cell(raw) == safe


def test_csv_has_one_row_per_document_with_header_fields() -> None:
    invoice = Invoice(
        supplier_name="=cmd|' /C calc'!A0",
        supplier_tax_id="DE123456789",
        invoice_number="INV-7",
        invoice_date=date(2026, 11, 30),
        currency="EUR",
        subtotal=Decimal("100.00"),
        tax=Decimal("19.00"),
        total=Decimal("-119.00"),
        line_items=[LineItem(description="Work", amount=Decimal("100.00"))],
    )

    text = to_csv([ExportRow(document("@evil.pdf"), invoice), ExportRow(document(), None)])

    assert text.splitlines()[0] == ",".join(CSV_COLUMNS)
    full, empty = read_csv(text)
    assert full["supplier_name"] == "'=cmd|' /C calc'!A0"
    assert full["original_filename"] == "'@evil.pdf"
    assert (full["invoice_date"], full["due_date"], full["total"]) == ("2026-11-30", "", "-119.00")
    assert (full["uploaded_at"], full["line_items"]) == ("2026-12-01T09:30:00+00:00", "1")
    assert empty["status"] == "extracted"
    assert empty["supplier_name"] == ""
    assert empty["line_items"] == ""


def test_stored_invoice_reads_the_json_an_extraction_keeps() -> None:
    invoice = Invoice(invoice_number="A-1", total=Decimal("5.10"))
    extraction = Extraction(invoice=invoice.model_dump(mode="json"))

    assert stored_invoice(extraction) == invoice
    assert stored_invoice(Extraction(invoice=None)) is None
    assert stored_invoice(None) is None
    assert stored_invoice(Extraction(invoice={"unknown_field": 1})) is None


def test_a_cursor_round_trips() -> None:
    position = Position(datetime(2026, 12, 1, 9, 30, 0, 123456, tzinfo=UTC), uuid.uuid4())

    assert decode_cursor(encode_cursor(position)) == position


def raw_cursor(data: object) -> str:
    return base64.urlsafe_b64encode(json.dumps(data).encode()).decode().rstrip("=")


@pytest.mark.parametrize(
    "cursor",
    [
        "not-base64!",
        raw_cursor("just a string"),
        raw_cursor({}),
        raw_cursor({"t": "yesterday", "id": str(uuid.UUID(int=1))}),
        raw_cursor({"t": UPLOADED.isoformat(), "id": "not-a-uuid"}),
        raw_cursor({"t": "2026-12-01T09:30:00", "id": str(uuid.UUID(int=1))}),  # no timezone
    ],
)
def test_a_broken_cursor_is_rejected(cursor: str) -> None:
    with pytest.raises(InvalidCursorError):
        decode_cursor(cursor)
