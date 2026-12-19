"""What the PO and duplicate checks compare an invoice with, as plain values.

The worker fills these from the database, the evals from the dataset files. Lookups
use normalized keys, so `PO-2026-07041` matches `po 2026 07041` and `Quellmark
Logistics Ltd.` matches `QUELLMARK LOGISTICS LTD`.
"""

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from invoiceflow.extraction.normalize import normalize_id, normalize_name
from invoiceflow.extraction.schema import Invoice


@dataclass(frozen=True)
class SupplierInfo:
    code: str  # the tenant's vendor number
    name: str
    tax_id: str | None
    currency: str


@dataclass(frozen=True)
class PurchaseOrderLineInfo:
    description: str
    quantity: Decimal
    unit_price: Decimal


@dataclass(frozen=True)
class PurchaseOrderInfo:
    po_number: str
    supplier_code: str
    currency: str
    lines: tuple[PurchaseOrderLineInfo, ...]

    @property
    def total(self) -> Decimal:
        return sum((line.quantity * line.unit_price for line in self.lines), Decimal(0))


class VendorMaster:
    """A tenant's suppliers and purchase orders, indexed for the checks."""

    def __init__(
        self,
        suppliers: Iterable[SupplierInfo] = (),
        purchase_orders: Iterable[PurchaseOrderInfo] = (),
    ) -> None:
        self._suppliers = {supplier.code: supplier for supplier in suppliers}
        self._by_tax_id: dict[str, SupplierInfo] = {}
        self._by_name: dict[str, SupplierInfo] = {}
        for supplier in self._suppliers.values():
            if supplier.tax_id and (tax_key := normalize_id(supplier.tax_id)):
                self._by_tax_id[tax_key] = supplier
            if name_key := normalize_name(supplier.name):
                self._by_name[name_key] = supplier
        self._orders: dict[str, PurchaseOrderInfo] = {}
        for order in purchase_orders:
            if po_key := normalize_id(order.po_number):
                self._orders[po_key] = order

    def supplier(self, code: str) -> SupplierInfo | None:
        return self._suppliers.get(code)

    def find_supplier(self, invoice: Invoice) -> SupplierInfo | None:
        """The invoice's supplier: by tax ID first, then by name.

        The name fallback matters: a model may read the buyer's tax ID, printed on the
        same page, as the supplier's.
        """
        if invoice.supplier_tax_id and (tax_key := normalize_id(invoice.supplier_tax_id)):
            found = self._by_tax_id.get(tax_key)
            if found is not None:
                return found
        if invoice.supplier_name and (name_key := normalize_name(invoice.supplier_name)):
            return self._by_name.get(name_key)
        return None

    def purchase_order(self, po_number: str) -> PurchaseOrderInfo | None:
        po_key = normalize_id(po_number)
        return self._orders.get(po_key) if po_key else None


@dataclass(frozen=True)
class InvoiceKeys:
    """What the duplicate check compares. Stored with each extraction (indexed)."""

    supplier_key: str | None
    invoice_number_key: str | None
    total: Decimal | None
    invoice_date: date | None


def invoice_keys(invoice: Invoice, vendor: VendorMaster) -> InvoiceKeys:
    """The supplier is its vendor code when the vendor master knows it, otherwise its
    normalized tax ID or name, so duplicates of unknown suppliers are still found."""
    supplier = vendor.find_supplier(invoice)
    supplier_key: str | None = None
    if supplier is not None:
        supplier_key = f"code:{supplier.code}"
    elif invoice.supplier_tax_id and (tax_key := normalize_id(invoice.supplier_tax_id)):
        supplier_key = f"tax:{tax_key}"
    elif invoice.supplier_name and (name_key := normalize_name(invoice.supplier_name)):
        supplier_key = f"name:{name_key}"
    number_key = normalize_id(invoice.invoice_number) if invoice.invoice_number else None
    return InvoiceKeys(supplier_key, number_key, invoice.total, invoice.invoice_date)


@dataclass(frozen=True)
class KnownInvoice:
    """An earlier invoice of the tenant, as the duplicate check sees it."""

    document_id: str
    reference: str  # how a reason names it, for example "inv-0006.pdf"
    keys: InvoiceKeys
