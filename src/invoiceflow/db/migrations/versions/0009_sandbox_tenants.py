"""Sandbox tenants: an expiry time and the address that opened them.

Revision ID: 0009
Revises: 0008
Create Date: 2026-12-21 12:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0009"
down_revision: str | Sequence[str] | None = "0008"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("tenants", sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("tenants", sa.Column("created_from_ip", sa.String(length=64), nullable=True))
    op.create_index(op.f("ix_tenants_expires_at"), "tenants", ["expires_at"], unique=False)
    op.create_index(
        op.f("ix_tenants_created_from_ip"), "tenants", ["created_from_ip"], unique=False
    )


def downgrade() -> None:
    op.drop_index(op.f("ix_tenants_created_from_ip"), table_name="tenants")
    op.drop_index(op.f("ix_tenants_expires_at"), table_name="tenants")
    op.drop_column("tenants", "created_from_ip")
    op.drop_column("tenants", "expires_at")
