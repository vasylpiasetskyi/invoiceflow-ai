"""Types shared by every check: the result, the context and the settings."""

from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from enum import StrEnum

from pydantic import BaseModel, ConfigDict

from invoiceflow.checks.vendor import KnownInvoice, VendorMaster

# Stored with every set of results, like the prompt id with an extraction. A change in
# what a check flags is a new version, so stored results and reports stay comparable.
CHECKS_VERSION = "checks-v1"

_CENT = Decimal("0.01")


class CheckName(StrEnum):
    REQUIRED_FIELDS = "required_fields"
    ARITHMETIC = "arithmetic"
    DATE_SANITY = "date_sanity"
    PO_MATCH = "po_match"
    DUPLICATE = "duplicate"


class Outcome(StrEnum):
    PASSED = "passed"
    FAILED = "failed"
    SKIPPED = "skipped"  # not enough data to run; `reasons` says what was missing


class CheckResult(BaseModel):
    """What one check found. `reasons` holds one sentence per finding."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: CheckName
    outcome: Outcome
    reasons: list[str] = []

    @classmethod
    def from_findings(cls, name: CheckName, findings: list[str]) -> "CheckResult":
        return cls(
            name=name,
            outcome=Outcome.FAILED if findings else Outcome.PASSED,
            reasons=findings,
        )

    @classmethod
    def skipped(cls, name: CheckName, reason: str) -> "CheckResult":
        return cls(name=name, outcome=Outcome.SKIPPED, reasons=[reason])


class CheckReport(BaseModel):
    """Every check's result for one invoice, as stored and as the API returns it."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    version: str
    results: list[CheckResult]

    def failed(self) -> list[CheckName]:
        return [result.name for result in self.results if result.outcome is Outcome.FAILED]


@dataclass(frozen=True)
class CheckSettings:
    # Largest difference between two amounts that is still rounding, not an error.
    amount_tolerance: Decimal = _CENT
    # An invoice older than this is suspicious (re-sent, or a misread year).
    max_invoice_age_days: int = 365
    # Longest accepted time between the invoice date and the due date.
    max_payment_term_days: int = 120
    # How far billed quantities and unit prices may exceed the PO, in percent.
    po_quantity_tolerance_percent: Decimal = Decimal(5)
    po_price_tolerance_percent: Decimal = Decimal(2)
    # Same supplier and total within this many days: a possible duplicate.
    duplicate_window_days: int = 7


@dataclass(frozen=True)
class CheckContext:
    """Everything a check may look at besides the invoice. Checks do no I/O."""

    today: date  # the reference date for date checks; fixed in evals
    settings: CheckSettings = field(default_factory=CheckSettings)
    vendor: VendorMaster = field(default_factory=VendorMaster)
    # Earlier invoices of the tenant, for the duplicate check, and this document's id,
    # so a re-processed document never matches itself.
    earlier: tuple[KnownInvoice, ...] = ()
    document_id: str | None = None


def money(value: Decimal) -> str:
    """An amount for a reason: two decimals, unless that would hide a difference."""
    if value == value.quantize(_CENT):
        return f"{value.quantize(_CENT)}"
    return f"{value.normalize():f}"


def number(value: Decimal) -> str:
    """A quantity for a reason, without trailing zeros: 2, 2.5."""
    return f"{value.normalize():f}"
