"""Checks that need only the invoice itself: required fields, arithmetic, dates."""

from datetime import timedelta
from decimal import Decimal

from invoiceflow.checks.base import CheckContext, CheckName, CheckResult, money, number
from invoiceflow.extraction.schema import Invoice

# Fields an accounts payable team needs before it can pay. Every invoice in this demo
# needs a PO; non-PO invoices (utilities, subscriptions) would need a per-supplier rule.
REQUIRED_FIELDS: dict[str, str] = {
    "supplier_name": "supplier name",
    "supplier_tax_id": "supplier tax ID",
    "invoice_number": "invoice number",
    "invoice_date": "invoice date",
    "due_date": "due date",
    "currency": "currency",
    "po_number": "PO number",
    "total": "total",
}


def check_required_fields(invoice: Invoice, context: CheckContext) -> CheckResult:
    missing = [
        f"{label} is missing"
        for name, label in REQUIRED_FIELDS.items()
        if getattr(invoice, name) is None
    ]
    return CheckResult.from_findings(CheckName.REQUIRED_FIELDS, missing)


# Decimals of a currency's smallest unit (ISO 4217), where it is not 2.
_MINOR_UNITS: dict[str, int] = {
    "JPY": 0,
    "KRW": 0,
    "ISK": 0,
    "BHD": 3,
    "JOD": 3,
    "KWD": 3,
    "OMR": 3,
    "TND": 3,
}


def check_arithmetic(invoice: Invoice, context: CheckContext) -> CheckResult:
    """Lines: quantity x unit price = amount; lines sum to the subtotal; subtotal + tax
    = total; no amount has more decimals than its currency has (unit prices may).
    Each comparison runs only when its values are present; missing values are the
    required-fields check's business."""
    tolerance = context.settings.amount_tolerance
    findings = _precision_findings(invoice)
    compared = 0

    for number_, line in enumerate(invoice.line_items, start=1):
        if line.quantity is None or line.unit_price is None or line.amount is None:
            continue
        compared += 1
        expected = line.quantity * line.unit_price
        if _differ(expected, line.amount, tolerance):
            findings.append(
                f"line {number_}: {number(line.quantity)} x {money(line.unit_price)} = "
                f"{money(expected)}, not {money(line.amount)}"
            )

    amounts = [line.amount for line in invoice.line_items]
    if invoice.subtotal is not None and amounts and None not in amounts:
        compared += 1
        lines_sum = sum((amount for amount in amounts if amount is not None), Decimal(0))
        if _differ(lines_sum, invoice.subtotal, tolerance):
            findings.append(
                f"subtotal {money(invoice.subtotal)} is not the sum of the lines {money(lines_sum)}"
            )

    if invoice.subtotal is not None and invoice.tax is not None and invoice.total is not None:
        compared += 1
        expected_total = invoice.subtotal + invoice.tax
        if _differ(expected_total, invoice.total, tolerance):
            findings.append(
                f"total {money(invoice.total)} is not subtotal {money(invoice.subtotal)} + "
                f"tax {money(invoice.tax)} = {money(expected_total)}"
            )

    if compared == 0 and not findings:
        return CheckResult.skipped(CheckName.ARITHMETIC, "no amounts to compare")
    return CheckResult.from_findings(CheckName.ARITHMETIC, findings)


def check_date_sanity(invoice: Invoice, context: CheckContext) -> CheckResult:
    """The invoice date is not in the future or too old; the due date follows it within
    the longest accepted payment term."""
    settings = context.settings
    issued, due = invoice.invoice_date, invoice.due_date
    if issued is None:
        return CheckResult.skipped(CheckName.DATE_SANITY, "no invoice date")

    findings: list[str] = []
    if issued > context.today:
        findings.append(f"invoice date {issued} is after today ({context.today})")
    elif context.today - issued > timedelta(days=settings.max_invoice_age_days):
        findings.append(
            f"invoice date {issued} is more than {settings.max_invoice_age_days} days "
            f"before today ({context.today})"
        )
    if due is not None:
        if due < issued:
            findings.append(f"due date {due} is before the invoice date {issued}")
        elif due - issued > timedelta(days=settings.max_payment_term_days):
            findings.append(
                f"due date {due} is {(due - issued).days} days after the invoice date; "
                f"the longest accepted term is {settings.max_payment_term_days} days"
            )
    return CheckResult.from_findings(CheckName.DATE_SANITY, findings)


def _precision_findings(invoice: Invoice) -> list[str]:
    """An amount with too many decimals is a misread (222.075 for 222.07), even when
    the sums still agree."""
    places = _MINOR_UNITS.get(invoice.currency or "", 2)
    amounts = [
        *(
            (f"line {index} amount", line.amount)
            for index, line in enumerate(invoice.line_items, 1)
        ),
        ("subtotal", invoice.subtotal),
        ("tax", invoice.tax),
        ("total", invoice.total),
    ]
    return [
        f"{label} {number(amount)} has more than {places} decimals"
        for label, amount in amounts
        if amount is not None and amount != amount.quantize(Decimal(1).scaleb(-places))
    ]


def _differ(a: Decimal, b: Decimal, tolerance: Decimal) -> bool:
    return abs(a - b) > tolerance
