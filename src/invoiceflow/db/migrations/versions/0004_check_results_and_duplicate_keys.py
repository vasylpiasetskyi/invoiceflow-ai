"""Check results and duplicate lookup keys on extractions; a normalized PO key.

Existing purchase orders get their `po_key` here. The rule is copied, not imported, so
this migration keeps doing what it did if `normalize_id` changes later.

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-19 12:13:51.248212
"""

import re
import unicodedata
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0004"
down_revision: str | Sequence[str] | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_ID_SEPARATORS = re.compile(r"[\s.\-_/#:]")


def _po_key(po_number: str) -> str:
    """`normalize_id` as of this migration."""
    return _ID_SEPARATORS.sub("", unicodedata.normalize("NFKC", po_number)).upper()


def upgrade() -> None:
    op.add_column(
        "extractions", sa.Column("checks", postgresql.JSONB(astext_type=sa.Text()), nullable=True)
    )
    op.add_column("extractions", sa.Column("supplier_key", sa.String(length=300), nullable=True))
    op.add_column(
        "extractions", sa.Column("invoice_number_key", sa.String(length=100), nullable=True)
    )
    op.add_column(
        "extractions", sa.Column("total", sa.Numeric(precision=18, scale=4), nullable=True)
    )
    op.add_column("extractions", sa.Column("invoice_date", sa.Date(), nullable=True))
    op.create_index(
        "ix_extractions_tenant_id_supplier_key",
        "extractions",
        ["tenant_id", "supplier_key"],
        unique=False,
    )
    op.add_column("purchase_orders", sa.Column("po_key", sa.String(length=50), nullable=True))
    conn = op.get_bind()
    orders = conn.execute(sa.text("SELECT id, po_number FROM purchase_orders")).all()
    for order_id, po_number in orders:
        conn.execute(
            sa.text("UPDATE purchase_orders SET po_key = :key WHERE id = :id"),
            {"key": _po_key(po_number), "id": order_id},
        )
    op.alter_column("purchase_orders", "po_key", nullable=False)
    op.create_unique_constraint(
        op.f("uq_purchase_orders_tenant_id_po_key"), "purchase_orders", ["tenant_id", "po_key"]
    )


def downgrade() -> None:
    op.drop_constraint(
        op.f("uq_purchase_orders_tenant_id_po_key"), "purchase_orders", type_="unique"
    )
    op.drop_column("purchase_orders", "po_key")
    op.drop_index("ix_extractions_tenant_id_supplier_key", table_name="extractions")
    op.drop_column("extractions", "invoice_date")
    op.drop_column("extractions", "total")
    op.drop_column("extractions", "invoice_number_key")
    op.drop_column("extractions", "supplier_key")
    op.drop_column("extractions", "checks")
