"""Importing the vendor master, on a real Postgres."""

import json
import uuid
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from invoiceflow import cli
from invoiceflow.db.models import PurchaseOrder, PurchaseOrderLine, Supplier, Tenant
from invoiceflow.db.repositories import MasterDataRepository
from invoiceflow.masterdata.importer import (
    MasterDataError,
    import_master_data,
    parse_master_data,
    read_master_data,
    tenant_id_by_name,
)
from tests.integration.helpers import Sessions

ROOT = Path(__file__).resolve().parents[2]
DATASET = ROOT / "evals" / "dataset" / "v1"
SUPPLIERS = DATASET / "suppliers.json"
PURCHASE_ORDERS = DATASET / "purchase_orders.json"

pytestmark = pytest.mark.anyio


def supplier(code: str = "sup-01", **changes: Any) -> dict[str, Any]:
    return {
        "supplier_id": code,
        "name": f"Supplier {code}",
        "tax_id": f"GB{code}",
        "currency": "GBP",
        "address": {"street": "1 Test Road"},  # ignored
        **changes,
    }


def order(number: str = "PO-1", supplier_code: str = "sup-01", **changes: Any) -> dict[str, Any]:
    return {
        "po_number": number,
        "supplier_id": supplier_code,
        "order_date": "2026-01-16",
        "currency": "GBP",
        "lines": [
            {"description": "Packaging, cartons", "quantity": "10", "unit_price": "64.36"},
            {"description": "Handling fee", "quantity": "2", "unit_price": "3.06"},
        ],
        **changes,
    }


async def new_tenant(sessions: Sessions, name: str) -> uuid.UUID:
    async with sessions() as session:
        tenant = Tenant(name=name)
        session.add(tenant)
        await session.commit()
    return tenant.id


async def count(
    sessions: Sessions, model: type[Supplier | PurchaseOrder | PurchaseOrderLine]
) -> int:
    async with sessions() as session:
        return await session.scalar(select(func.count()).select_from(model)) or 0


async def test_the_dataset_master_data_imports_and_a_second_import_changes_nothing(
    sessionmaker: Sessions,
) -> None:
    tenant_id = await new_tenant(sessionmaker, "acme")
    data = read_master_data(SUPPLIERS, PURCHASE_ORDERS)
    line_count = sum(len(po.lines) for po in data.purchase_orders)

    async with sessionmaker() as session:
        first = await import_master_data(session, tenant_id, data)
        await session.commit()
    async with sessionmaker() as session:
        second = await import_master_data(session, tenant_id, data)
        await session.commit()

    assert (first.suppliers_created, first.purchase_orders_created) == (12, 143)
    assert (first.suppliers_updated, first.purchase_orders_updated) == (0, 0)
    assert (second.suppliers_created, second.purchase_orders_created) == (0, 0)
    assert (second.suppliers_updated, second.purchase_orders_updated) == (12, 143)
    assert await count(sessionmaker, Supplier) == 12
    assert await count(sessionmaker, PurchaseOrder) == 143
    assert await count(sessionmaker, PurchaseOrderLine) == line_count


async def test_a_reimport_updates_the_supplier_and_replaces_the_lines(
    sessionmaker: Sessions,
) -> None:
    tenant_id = await new_tenant(sessionmaker, "acme")
    async with sessionmaker() as session:
        await import_master_data(session, tenant_id, parse_master_data([supplier()], [order()]))
        await session.commit()

    changed_order = order(
        lines=[{"description": "Handling fee", "quantity": "5", "unit_price": "3.50"}]
    )
    async with sessionmaker() as session:
        await import_master_data(
            session,
            tenant_id,
            parse_master_data([supplier(name="Renamed Ltd")], [changed_order]),
        )
        await session.commit()

    async with sessionmaker() as session:
        repo = MasterDataRepository(session, tenant_id)
        [stored_supplier] = await repo.suppliers()
        po = await repo.purchase_order("PO-1")
        assert po is not None
        lines = await repo.lines(po.id)
    assert stored_supplier.name == "Renamed Ltd"
    assert [(line.line_no, line.description, line.quantity, line.unit_price) for line in lines] == [
        (1, "Handling fee", Decimal(5), Decimal("3.5"))
    ]


async def test_a_purchase_order_of_another_tenant_is_never_found(sessionmaker: Sessions) -> None:
    acme = await new_tenant(sessionmaker, "acme")
    other = await new_tenant(sessionmaker, "other")
    async with sessionmaker() as session:
        await import_master_data(session, acme, parse_master_data([supplier()], [order()]))
        await session.commit()

    async with sessionmaker() as session:
        repo = MasterDataRepository(session, other)
        assert await repo.purchase_order("PO-1") is None
        assert await repo.suppliers() == []
        assert await repo.purchase_orders() == []
        acme_po = await MasterDataRepository(session, acme).purchase_order("PO-1")
        assert acme_po is not None
        assert await repo.lines(acme_po.id) == []


async def test_two_tenants_can_use_the_same_codes_and_po_numbers(sessionmaker: Sessions) -> None:
    data = parse_master_data([supplier()], [order()])
    for name in ("acme", "other"):
        tenant_id = await new_tenant(sessionmaker, name)
        async with sessionmaker() as session:
            await import_master_data(session, tenant_id, data)
            await session.commit()

    assert await count(sessionmaker, PurchaseOrder) == 2


async def test_a_purchase_order_of_an_unknown_supplier_writes_nothing(
    sessionmaker: Sessions,
) -> None:
    tenant_id = await new_tenant(sessionmaker, "acme")

    async with sessionmaker() as session:
        with pytest.raises(MasterDataError, match="unknown supplier codes: sup-99"):
            await import_master_data(
                session,
                tenant_id,
                parse_master_data([supplier()], [order(supplier_code="sup-99")]),
            )
        await session.rollback()

    assert await count(sessionmaker, Supplier) == 0


@pytest.mark.parametrize(
    ("suppliers", "orders", "message"),
    [
        ([supplier(), supplier()], [], "supplier code listed more than once: sup-01"),
        ([supplier()], [order(), order()], "PO number listed more than once: PO-1 = PO-1"),
        ([supplier()], [order(), order("po 1")], "PO number listed more than once: PO-1 = po 1"),
    ],
)
async def test_repeated_codes_in_the_files_are_refused(
    sessionmaker: Sessions,
    suppliers: list[dict[str, Any]],
    orders: list[dict[str, Any]],
    message: str,
) -> None:
    tenant_id = await new_tenant(sessionmaker, "acme")
    async with sessionmaker() as session:
        with pytest.raises(MasterDataError, match=message):
            await import_master_data(session, tenant_id, parse_master_data(suppliers, orders))


@pytest.mark.parametrize(
    "bad_order",
    [
        order(lines=[]),
        order(currency="pounds"),
        order(lines=[{"description": "x", "quantity": "0", "unit_price": "1"}]),
        order(lines=[{"description": "x", "quantity": "1", "unit_price": "-1"}]),
    ],
)
def test_malformed_records_are_refused(bad_order: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        parse_master_data([supplier()], [bad_order])


async def test_an_unknown_tenant_is_refused(sessionmaker: Sessions) -> None:
    async with sessionmaker() as session:
        with pytest.raises(MasterDataError, match="no tenant named 'nobody'"):
            await tenant_id_by_name(session, "nobody")


async def test_the_database_refuses_a_purchase_order_of_another_tenants_supplier(
    sessionmaker: Sessions,
) -> None:
    acme = await new_tenant(sessionmaker, "acme")
    other = await new_tenant(sessionmaker, "other")
    async with sessionmaker() as session:
        await import_master_data(session, acme, parse_master_data([supplier()], []))
        await session.commit()
        [acme_supplier] = await MasterDataRepository(session, acme).suppliers()

    async with sessionmaker() as session:
        session.add(
            PurchaseOrder(
                tenant_id=other,
                po_number="PO-X",
                po_key="POX",
                supplier_id=acme_supplier.id,
                order_date=acme_supplier.created_at.date(),
                currency="GBP",
            )
        )
        with pytest.raises(IntegrityError, match="fk_purchase_orders_tenant_id_suppliers"):
            await session.commit()


def test_the_cli_imports_into_an_existing_tenant(
    migrated: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    """Synchronous: the CLI runs its own event loop."""
    monkeypatch.setenv("DATABASE_URL", migrated)
    monkeypatch.chdir(tmp_path)  # no local .env
    suppliers = tmp_path / "suppliers.json"
    orders = tmp_path / "orders.json"
    suppliers.write_text(json.dumps([supplier()]))
    orders.write_text(json.dumps([order()]))
    files = ["--suppliers", str(suppliers), "--purchase-orders", str(orders)]

    assert cli.main(["import-master-data", "--tenant", "acme", *files]) == 1
    assert "no tenant named 'acme'" in capsys.readouterr().err

    cli.main(["create-user", "--email", "a@example.com", "--role", "admin", "--tenant", "acme"])
    capsys.readouterr()
    assert cli.main(["import-master-data", "--tenant", "acme", *files]) == 0
    assert capsys.readouterr().out.strip() == (
        "tenant acme: suppliers 1 created, 0 updated; purchase orders 1 created, 0 updated"
    )

    assert (
        cli.main(
            [
                "import-master-data",
                "--tenant",
                "acme",
                "--suppliers",
                "missing.json",
                "--purchase-orders",
                str(orders),
            ]
        )
        == 1
    )
    assert "missing.json" in capsys.readouterr().err
