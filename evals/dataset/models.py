"""Files of the synthetic dataset: master data and one ground-truth file per document."""

from datetime import date
from decimal import Decimal
from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict

from invoiceflow.extraction.schema import Invoice

Layout = Literal["classic", "modern", "european", "compact"]
LAYOUTS: tuple[Layout, ...] = ("classic", "modern", "european", "compact")

_CONFIG = ConfigDict(extra="forbid", frozen=True)


class ProblemKind(StrEnum):
    """Problems injected into documents, to be caught by the business checks."""

    WRONG_TOTAL = "wrong_total"
    PO_MISMATCH = "po_mismatch"
    DUPLICATE = "duplicate"
    MISSING_FIELD = "missing_field"


class Problem(BaseModel):
    model_config = _CONFIG

    kind: ProblemKind
    detail: str


class Address(BaseModel):
    model_config = _CONFIG

    street: str
    city: str
    postcode: str
    country: str


class Buyer(BaseModel):
    """The invented company that receives every invoice in the dataset."""

    model_config = _CONFIG

    name: str
    tax_id: str
    address: Address


BUYER = Buyer(
    name="Larkspur Facility Services Ltd",
    tax_id="GB418229057",
    address=Address(
        street="4 Kestrel Yard", city="Ambleford", postcode="AF2 7QX", country="United Kingdom"
    ),
)


class Supplier(BaseModel):
    """A supplier as the buyer's vendor master knows it."""

    model_config = _CONFIG

    supplier_id: str
    name: str
    tax_id: str
    currency: str
    address: Address


class PurchaseOrderLine(BaseModel):
    model_config = _CONFIG

    description: str
    quantity: Decimal
    unit_price: Decimal


class PurchaseOrder(BaseModel):
    model_config = _CONFIG

    po_number: str
    supplier_id: str
    order_date: date
    currency: str
    lines: list[PurchaseOrderLine]


class DocumentTruth(BaseModel):
    """Ground truth for one document: the invoice exactly as printed, plus labels."""

    model_config = _CONFIG

    doc_id: str
    layout: Layout
    supplier_id: str
    tax_rate: Decimal  # percent, as printed next to the tax line
    invoice: Invoice
    problems: list[Problem]
