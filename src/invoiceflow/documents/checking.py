"""Run the business checks on a newly extracted invoice, with the tenant's data.

Call it inside the transaction that stores the extraction: it takes an advisory lock
per tenant and supplier, so an invoice and its duplicate saved at the same moment are
checked one after the other, and the second one sees the first. The same lock makes
"first invoice of this supplier" safe: of two at once, only one is the first.
"""

import uuid
from dataclasses import dataclass
from datetime import date

from sqlalchemy.ext.asyncio import AsyncSession

from invoiceflow.checks import (
    CheckContext,
    CheckReport,
    CheckSettings,
    InvoiceKeys,
    KnownInvoice,
    PurchaseOrderInfo,
    PurchaseOrderLineInfo,
    SupplierInfo,
    VendorMaster,
    invoice_keys,
    run_checks,
)
from invoiceflow.db.models import DocumentStatus
from invoiceflow.db.repositories import DocumentRepository, MasterDataRepository
from invoiceflow.extraction.schema import Invoice

_APPROVED = {DocumentStatus.APPROVED, DocumentStatus.AUTO_APPROVED}


@dataclass(frozen=True)
class CheckedInvoice:
    report: CheckReport
    keys: InvoiceKeys  # stored with the extraction, for later duplicate checks
    # An earlier document of the same supplier was approved (by a person or by routing).
    supplier_seen: bool


async def check_invoice(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    document_id: uuid.UUID,
    invoice: Invoice,
    settings: CheckSettings,
    today: date,
) -> CheckedInvoice:
    vendor = await _vendor_master(session, tenant_id, invoice)
    keys = invoice_keys(invoice, vendor)
    earlier: tuple[KnownInvoice, ...] = ()
    supplier_seen = False
    if keys.supplier_key is not None:
        documents = DocumentRepository(session, tenant_id)
        await documents.lock_supplier(keys.supplier_key)
        rows = await documents.invoices_of_supplier(keys.supplier_key, exclude=document_id)
        earlier = tuple(
            KnownInvoice(
                document_id=str(document.id),
                reference=f"{document.original_filename} ({document.id})",
                keys=InvoiceKeys(
                    extraction.supplier_key,
                    extraction.invoice_number_key,
                    extraction.total,
                    extraction.invoice_date,
                ),
            )
            for document, extraction in rows
        )
        supplier_seen = any(document.status in _APPROVED for document, _ in rows)
    context = CheckContext(
        today=today,
        settings=settings,
        vendor=vendor,
        earlier=earlier,
        document_id=str(document_id),
    )
    return CheckedInvoice(run_checks(invoice, context), keys, supplier_seen)


async def _vendor_master(
    session: AsyncSession, tenant_id: uuid.UUID, invoice: Invoice
) -> VendorMaster:
    """All suppliers (a vendor master is small), and only the PO the invoice names."""
    master = MasterDataRepository(session, tenant_id)
    suppliers = await master.suppliers()
    orders: list[PurchaseOrderInfo] = []
    if invoice.po_number is not None:
        order = await master.purchase_order(invoice.po_number)
        if order is not None:
            codes = {supplier.id: supplier.code for supplier in suppliers}
            lines = await master.lines(order.id)
            orders.append(
                PurchaseOrderInfo(
                    po_number=order.po_number,
                    supplier_code=codes[order.supplier_id],
                    currency=order.currency,
                    lines=tuple(
                        PurchaseOrderLineInfo(line.description, line.quantity, line.unit_price)
                        for line in lines
                    ),
                )
            )
    return VendorMaster(
        (
            SupplierInfo(supplier.code, supplier.name, supplier.tax_id, supplier.currency)
            for supplier in suppliers
        ),
        orders,
    )
