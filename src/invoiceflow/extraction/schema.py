"""Structured invoice data.

One schema serves three purposes: the ground truth written by the dataset generator,
the predictions scored by the eval harness, and the output the extractor asks the LLM for.

The schema describes what is printed on a document, so every field may be missing
(`None`). Whether a field is required is a business rule checked later, not a parsing
error: an invoice without a due date is still a valid extraction result.
"""

from datetime import date
from decimal import Decimal
from typing import Annotated

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, StringConstraints


def _blank_to_none(value: object) -> object:
    """Treat an empty or whitespace-only string as a missing value."""
    if isinstance(value, str) and not value.strip():
        return None
    return value


def _clean_currency(value: object) -> object:
    """Strip and upper-case a currency code before the pattern check runs."""
    value = _blank_to_none(value)
    if isinstance(value, str):
        return value.strip().upper()
    return value


Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
OptionalText = Annotated[Text | None, BeforeValidator(_blank_to_none)]
CurrencyCode = Annotated[str, StringConstraints(pattern=r"^[A-Z]{3}$")]

_MODEL_CONFIG = ConfigDict(extra="forbid", frozen=True)


class LineItem(BaseModel):
    """One row of the invoice's line-item table."""

    model_config = _MODEL_CONFIG

    description: Text = Field(description="Item or service description as printed.")
    quantity: Decimal | None = Field(default=None, description="Quantity as printed.")
    unit_price: Decimal | None = Field(default=None, description="Price per unit, no symbol.")
    amount: Decimal | None = Field(default=None, description="Line total, no symbol.")


class Invoice(BaseModel):
    """The fields extracted from one supplier invoice."""

    model_config = _MODEL_CONFIG

    supplier_name: OptionalText = Field(default=None, description="Legal name of the seller.")
    supplier_tax_id: OptionalText = Field(
        default=None, description="Seller's VAT or tax ID as printed."
    )
    invoice_number: OptionalText = Field(default=None, description="Invoice number as printed.")
    invoice_date: date | None = Field(default=None, description="Issue date.")
    due_date: date | None = Field(default=None, description="Payment due date.")
    currency: Annotated[CurrencyCode | None, BeforeValidator(_clean_currency)] = Field(
        default=None, description="ISO 4217 code, for example EUR."
    )
    po_number: OptionalText = Field(
        default=None, description="Buyer's purchase order number, if printed."
    )
    subtotal: Decimal | None = Field(default=None, description="Total before tax.")
    tax: Decimal | None = Field(default=None, description="Total tax amount.")
    total: Decimal | None = Field(default=None, description="Amount due, including tax.")
    line_items: list[LineItem] = Field(
        default_factory=list, description="Line items in printed order."
    )
