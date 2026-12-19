"""Checks against other data: the purchase order, and the tenant's earlier invoices."""

from collections import defaultdict
from decimal import Decimal

from invoiceflow.checks.base import CheckContext, CheckName, CheckResult, money, number
from invoiceflow.checks.vendor import PurchaseOrderInfo, PurchaseOrderLineInfo, invoice_keys
from invoiceflow.extraction.normalize import normalize_id, normalize_name
from invoiceflow.extraction.schema import Invoice

_HUNDRED = Decimal(100)


def check_po_match(invoice: Invoice, context: CheckContext) -> CheckResult:
    """The PO exists, belongs to the invoice's supplier, has the same currency, lists
    every invoice line, and is not exceeded beyond the tolerances. Lower quantities
    (a partial delivery) and lower prices pass. The supplier's tax ID, when the invoice
    has one, is the one in the vendor master: a model may read the buyer's tax ID,
    printed on the same page, as the supplier's."""
    if invoice.po_number is None:
        return CheckResult.skipped(CheckName.PO_MATCH, "no PO number")
    order = context.vendor.purchase_order(invoice.po_number)
    if order is None:
        return CheckResult.from_findings(
            CheckName.PO_MATCH, [f"PO {invoice.po_number} is not in the purchase orders"]
        )

    findings: list[str] = []
    supplier = context.vendor.find_supplier(invoice)
    if supplier is None:
        findings.append(f"supplier {invoice.supplier_name!r} is not in the vendor master")
    elif supplier.code != order.supplier_code:
        owner = context.vendor.supplier(order.supplier_code)
        owner_name = owner.name if owner else order.supplier_code
        findings.append(f"PO {order.po_number} belongs to {owner_name}, not to {supplier.name}")
    if supplier is not None:
        findings += _tax_id_findings(invoice, supplier.tax_id)
    if invoice.currency is not None and invoice.currency != order.currency:
        findings.append(f"currency {invoice.currency} differs from the PO's {order.currency}")
    findings += _line_findings(invoice, order, context)
    return CheckResult.from_findings(CheckName.PO_MATCH, findings)


def _tax_id_findings(invoice: Invoice, known: str | None) -> list[str]:
    """A missing tax ID is the required-fields check's business."""
    if invoice.supplier_tax_id is None or known is None:
        return []
    if normalize_id(invoice.supplier_tax_id) == normalize_id(known):
        return []
    return [f"supplier tax ID {invoice.supplier_tax_id} is not the vendor master's {known}"]


def _line_findings(invoice: Invoice, order: PurchaseOrderInfo, context: CheckContext) -> list[str]:
    settings = context.settings
    open_lines: dict[str | None, list[PurchaseOrderLineInfo]] = defaultdict(list)
    for po_line in order.lines:
        open_lines[normalize_name(po_line.description)].append(po_line)

    findings: list[str] = []
    for index, line in enumerate(invoice.line_items, start=1):
        candidates = open_lines.get(normalize_name(line.description))
        if not candidates:
            findings.append(f"line {index} {line.description!r} is not on PO {order.po_number}")
            continue
        po_line = candidates.pop(0)  # a description listed twice matches in order
        if line.quantity is not None:
            over = _over(line.quantity, po_line.quantity, settings.po_quantity_tolerance_percent)
            if over:
                findings.append(
                    f"line {index} quantity {number(line.quantity)} is {over} the PO "
                    f"quantity {number(po_line.quantity)}"
                )
        if line.unit_price is not None:
            over = _over(line.unit_price, po_line.unit_price, settings.po_price_tolerance_percent)
            if over:
                findings.append(
                    f"line {index} unit price {money(line.unit_price)} is {over} the PO "
                    f"price {money(po_line.unit_price)}"
                )
    return findings


def _over(billed: Decimal, ordered: Decimal, tolerance_percent: Decimal) -> str | None:
    """How far `billed` is above `ordered`, if more than the tolerance allows."""
    if billed <= ordered * (1 + tolerance_percent / _HUNDRED):
        return None
    if ordered == 0:
        return "above"
    return f"{(billed - ordered) / ordered * _HUNDRED:.1f}% above"


def check_duplicate(invoice: Invoice, context: CheckContext) -> CheckResult:
    """Another document of the tenant is the same invoice: the same supplier and invoice
    number (exact), or the same supplier and total within a few days (near)."""
    keys = invoice_keys(invoice, context.vendor)
    if keys.supplier_key is None:
        return CheckResult.skipped(CheckName.DUPLICATE, "no supplier to compare")
    window = context.settings.duplicate_window_days

    findings: list[str] = []
    for other in context.earlier:
        if other.document_id == context.document_id:
            continue
        theirs = other.keys
        if theirs.supplier_key != keys.supplier_key:
            continue
        if keys.invoice_number_key and theirs.invoice_number_key == keys.invoice_number_key:
            findings.append(
                f"same supplier and invoice number {invoice.invoice_number} as {other.reference}"
            )
        elif (
            keys.total is not None
            and theirs.total == keys.total
            and keys.invoice_date is not None
            and theirs.invoice_date is not None
            and abs((keys.invoice_date - theirs.invoice_date).days) <= window
        ):
            days = abs((keys.invoice_date - theirs.invoice_date).days)
            findings.append(
                f"possible duplicate: same supplier and total {money(keys.total)} as "
                f"{other.reference}, {days} days apart"
            )
    return CheckResult.from_findings(CheckName.DUPLICATE, findings)
