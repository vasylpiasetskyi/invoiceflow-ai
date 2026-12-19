"""Business checks on an extracted invoice.

A check is a pure function: `(invoice, context) -> CheckResult`. It does no I/O; the
context brings everything else (tolerances, the reference date, and later the vendor
master and earlier invoices). The worker and the evals build the context from
different sources and run exactly the same checks.
"""

from collections.abc import Callable

from invoiceflow.checks.base import (
    CHECKS_VERSION,
    CheckContext,
    CheckName,
    CheckReport,
    CheckResult,
    CheckSettings,
    Outcome,
)
from invoiceflow.checks.simple import check_arithmetic, check_date_sanity, check_required_fields
from invoiceflow.extraction.schema import Invoice

Check = Callable[[Invoice, CheckContext], CheckResult]

# In the order they are reported.
CHECKS: tuple[Check, ...] = (check_required_fields, check_arithmetic, check_date_sanity)


def run_checks(invoice: Invoice, context: CheckContext) -> CheckReport:
    return CheckReport(
        version=CHECKS_VERSION, results=[check(invoice, context) for check in CHECKS]
    )


__all__ = [
    "CHECKS",
    "CHECKS_VERSION",
    "Check",
    "CheckContext",
    "CheckName",
    "CheckReport",
    "CheckResult",
    "CheckSettings",
    "Outcome",
    "run_checks",
]
