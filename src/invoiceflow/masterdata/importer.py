"""Import a vendor master from JSON files: suppliers, then purchase orders.

The format is the synthetic dataset's (`suppliers.json`, `purchase_orders.json`).
The import is idempotent: a supplier is updated by its code, a purchase order by its
normalized number (its lines are replaced). A purchase order whose supplier code is not in the
tenant's vendor master is refused, and then nothing is written.
"""

import uuid
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, TypeAdapter
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from invoiceflow.db.models import PurchaseOrder, PurchaseOrderLine, Supplier, Tenant
from invoiceflow.db.repositories import MasterDataRepository
from invoiceflow.extraction.normalize import normalize_id

# Extra keys (such as a supplier's address) are allowed and ignored.
_CONFIG = ConfigDict(extra="ignore", frozen=True, populate_by_name=True)

Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
Currency = Annotated[str, StringConstraints(pattern=r"^[A-Z]{3}$")]


class SupplierRecord(BaseModel):
    model_config = _CONFIG

    code: Annotated[Text, StringConstraints(max_length=50)] = Field(alias="supplier_id")
    name: Annotated[Text, StringConstraints(max_length=255)]
    tax_id: Annotated[Text, StringConstraints(max_length=50)] | None = None
    currency: Currency


class PurchaseOrderLineRecord(BaseModel):
    model_config = _CONFIG

    description: Annotated[Text, StringConstraints(max_length=500)]
    quantity: Decimal = Field(gt=0)
    unit_price: Decimal = Field(ge=0)


class PurchaseOrderRecord(BaseModel):
    model_config = _CONFIG

    po_number: Annotated[Text, StringConstraints(max_length=50)]
    supplier_code: Text = Field(alias="supplier_id")
    order_date: date
    currency: Currency
    lines: list[PurchaseOrderLineRecord] = Field(min_length=1)


@dataclass(frozen=True)
class MasterData:
    suppliers: list[SupplierRecord]
    purchase_orders: list[PurchaseOrderRecord]


@dataclass(frozen=True)
class ImportReport:
    suppliers_created: int
    suppliers_updated: int
    purchase_orders_created: int
    purchase_orders_updated: int


class MasterDataError(ValueError):
    """The files cannot be imported as they are."""


_SUPPLIERS = TypeAdapter(list[SupplierRecord])
_PURCHASE_ORDERS = TypeAdapter(list[PurchaseOrderRecord])


def read_master_data(suppliers: Path, purchase_orders: Path) -> MasterData:
    """Read and validate both files. Raises `ValidationError` for a malformed file."""
    return MasterData(
        suppliers=_SUPPLIERS.validate_json(suppliers.read_bytes()),
        purchase_orders=_PURCHASE_ORDERS.validate_json(purchase_orders.read_bytes()),
    )


def parse_master_data(suppliers: object, purchase_orders: object) -> MasterData:
    """Validate already-parsed JSON (lists of objects)."""
    return MasterData(
        suppliers=_SUPPLIERS.validate_python(suppliers),
        purchase_orders=_PURCHASE_ORDERS.validate_python(purchase_orders),
    )


async def tenant_id_by_name(session: AsyncSession, name: str) -> uuid.UUID:
    tenant_id = await session.scalar(select(Tenant.id).where(Tenant.name == name.strip()))
    if tenant_id is None:
        raise MasterDataError(f"no tenant named {name.strip()!r} (create-user creates one)")
    return tenant_id


async def import_master_data(
    session: AsyncSession, tenant_id: uuid.UUID, data: MasterData
) -> ImportReport:
    """Create or update the tenant's suppliers and purchase orders. The caller commits."""
    _refuse_repeats("supplier code", [s.code for s in data.suppliers])
    _refuse_repeated_po_numbers([po.po_number for po in data.purchase_orders])
    repo = MasterDataRepository(session, tenant_id)

    suppliers = {supplier.code: supplier for supplier in await repo.suppliers()}
    suppliers_created = suppliers_updated = 0
    for record in data.suppliers:
        supplier = suppliers.get(record.code)
        if supplier is None:
            supplier = Supplier(tenant_id=tenant_id, code=record.code)
            repo.add(supplier)
            suppliers[record.code] = supplier
            suppliers_created += 1
        else:
            suppliers_updated += 1
        supplier.name = record.name
        supplier.tax_id = record.tax_id
        supplier.currency = record.currency
    await session.flush()  # new suppliers get their ids

    unknown = sorted({po.supplier_code for po in data.purchase_orders} - suppliers.keys())
    if unknown:
        raise MasterDataError(f"purchase orders name unknown supplier codes: {', '.join(unknown)}")

    orders = {po.po_key: po for po in await repo.purchase_orders()}
    orders_created = orders_updated = 0
    for wanted in data.purchase_orders:
        po_key = _po_key(wanted.po_number)
        order = orders.get(po_key)
        if order is None:
            order = PurchaseOrder(tenant_id=tenant_id, po_key=po_key)
            repo.add(order)
            orders_created += 1
        else:
            await repo.delete_lines(order.id)
            orders_updated += 1
        order.po_number = wanted.po_number
        order.supplier_id = suppliers[wanted.supplier_code].id
        order.order_date = wanted.order_date
        order.currency = wanted.currency
        await session.flush()  # a new order gets its id before its lines
        for number, line in enumerate(wanted.lines, start=1):
            repo.add(
                PurchaseOrderLine(
                    tenant_id=tenant_id,
                    purchase_order_id=order.id,
                    line_no=number,
                    description=line.description,
                    quantity=line.quantity,
                    unit_price=line.unit_price,
                )
            )
    await session.flush()
    return ImportReport(suppliers_created, suppliers_updated, orders_created, orders_updated)


def _po_key(po_number: str) -> str:
    key = normalize_id(po_number)
    if key is None:
        raise MasterDataError(f"PO number {po_number!r} has no letters or digits")
    return key


def _refuse_repeated_po_numbers(numbers: list[str]) -> None:
    """Numbers that normalize alike (`PO-1`, `po 1`) are the same PO."""
    by_key: dict[str, list[str]] = defaultdict(list)
    for po_number in numbers:
        by_key[_po_key(po_number)].append(po_number)
    repeated = [" = ".join(same) for same in by_key.values() if len(same) > 1]
    if repeated:
        raise MasterDataError(f"PO number listed more than once: {', '.join(repeated)}")


def _refuse_repeats(what: str, values: list[str]) -> None:
    repeated = sorted(value for value, count in Counter(values).items() if count > 1)
    if repeated:
        raise MasterDataError(f"{what} listed more than once: {', '.join(repeated)}")
