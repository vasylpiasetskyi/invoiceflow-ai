from datetime import date
from decimal import Decimal
from typing import Any

import pytest
from pydantic import ValidationError

from invoiceflow.extraction.schema import Invoice, LineItem


def full_invoice_data() -> dict[str, Any]:
    return {
        "supplier_name": "Northwind Paper Works Ltd",
        "supplier_tax_id": "GB123456789",
        "invoice_number": "INV-2026-0042",
        "invoice_date": "2026-03-14",
        "due_date": "2026-04-13",
        "currency": "GBP",
        "po_number": "PO-7781",
        "subtotal": "1234.50",
        "tax": "246.90",
        "total": "1481.40",
        "line_items": [
            {
                "description": "A4 copy paper, 5 boxes",
                "quantity": "5",
                "unit_price": "46.90",
                "amount": "234.50",
            },
            {"description": "Delivery", "quantity": "1", "unit_price": "1000", "amount": "1000.00"},
        ],
    }


def test_valid_invoice_parses_types() -> None:
    invoice = Invoice.model_validate(full_invoice_data())

    assert invoice.invoice_date == date(2026, 3, 14)
    assert invoice.total == Decimal("1481.40")
    assert invoice.line_items[0] == LineItem(
        description="A4 copy paper, 5 boxes",
        quantity=Decimal(5),
        unit_price=Decimal("46.90"),
        amount=Decimal("234.50"),
    )


def test_every_field_is_optional() -> None:
    invoice = Invoice()

    assert invoice.supplier_name is None
    assert invoice.total is None
    assert invoice.line_items == []


def test_line_item_needs_only_description() -> None:
    item = LineItem(description="Consulting")

    assert item.quantity is None
    assert item.amount is None


@pytest.mark.parametrize("field", ["supplier_name", "invoice_number", "po_number", "currency"])
def test_blank_text_becomes_none(field: str) -> None:
    assert getattr(Invoice.model_validate({field: "   "}), field) is None


def test_text_is_stripped_and_currency_upper_cased() -> None:
    invoice = Invoice.model_validate({"invoice_number": "  INV-1 ", "currency": " eur"})

    assert invoice.invoice_number == "INV-1"
    assert invoice.currency == "EUR"


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("invoice_date", "next Tuesday"),
        ("due_date", "2026-02-30"),
        ("total", "about 100"),
        ("total", "NaN"),
        ("subtotal", "Infinity"),
        ("currency", "EURO"),
        ("currency", "€"),
        ("line_items", "not a list"),
    ],
)
def test_rejects_bad_values(field: str, value: str) -> None:
    with pytest.raises(ValidationError):
        Invoice.model_validate({field: value})


def test_line_item_rejects_empty_description() -> None:
    with pytest.raises(ValidationError):
        LineItem(description="  ")


def test_rejects_unknown_fields() -> None:
    with pytest.raises(ValidationError):
        Invoice.model_validate({"supplier": "Northwind"})
    with pytest.raises(ValidationError):
        LineItem.model_validate({"description": "x", "price": "1"})


def test_is_immutable() -> None:
    invoice = Invoice(total=Decimal(1))

    with pytest.raises(ValidationError):
        invoice.total = Decimal(2)  # type: ignore[misc]


def test_json_round_trip_keeps_decimals_exact() -> None:
    invoice = Invoice.model_validate(full_invoice_data())

    restored = Invoice.model_validate_json(invoice.model_dump_json())

    assert restored == invoice
    assert str(restored.subtotal) == "1234.50"
    assert str(restored.line_items[1].unit_price) == "1000"


def test_json_schema_lists_all_fields() -> None:
    properties = Invoice.model_json_schema()["properties"]

    assert set(properties) == {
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
    }
