"""Visitor sandboxes: a private, short-lived tenant per visitor who wants to try a PDF.

A sandbox is a normal tenant with `expires_at` set: the usual tenant rule keeps it
apart from the demo and from every other sandbox. Its one user is an admin with no
password and no API key, reachable only through the session that opened it. The demo's
suppliers and purchase orders are loaded into it, so the dataset's invoices get the
same checks as in the demo.

The per-address limits count over sandboxes, so two queries here read across tenants:
how many sandboxes an address opened today, and how many files those hold. They read
counts only, never what a tenant uploaded. A day is a UTC day, as for the spend cap.

Cleanup (`delete_expired_sandboxes`, run by `invoiceflow cleanup-sandboxes` and by the
worker once an hour) deletes an expired sandbox's stored files, then all its rows and
the tenant. Its LLM calls stay in the ledger, so a deleted sandbox still counts toward
the day's spend. Retention is at least 24 hours, so a sandbox opened today still exists
for the rest of the day and the per-address count of sandboxes is exact. The file count
is not quite: files put today into a sandbox opened yesterday stop counting once that
sandbox is deleted, so an address can get at most one sandbox's worth of files more.
"""

import logging
import secrets
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from invoiceflow.db.base import Base
from invoiceflow.db.models import (
    ApiKey,
    AuditEvent,
    Correction,
    Document,
    Extraction,
    Job,
    PurchaseOrder,
    PurchaseOrderLine,
    Role,
    Supplier,
    Tenant,
    User,
    WebSession,
)
from invoiceflow.llm.budget import day_start
from invoiceflow.masterdata.importer import MasterData, import_master_data
from invoiceflow.settings import Settings
from invoiceflow.storage.base import Storage, tenant_documents_prefix

logger = logging.getLogger(__name__)

SANDBOX_PREFIX = "sandbox-"
SANDBOX_EMAIL_DOMAIN = "sandbox.invalid"  # a reserved name: never a real mailbox


class SandboxRefusedError(Exception):
    """A limit stops this. The message is written for the visitor."""


@dataclass(frozen=True)
class SandboxLimits:
    max_files: int
    max_files_per_ip_per_day: int
    max_per_ip_per_day: int
    retention: timedelta

    @classmethod
    def from_settings(cls, settings: Settings) -> "SandboxLimits":
        return cls(
            max_files=settings.sandbox_max_files,
            max_files_per_ip_per_day=settings.sandbox_max_files_per_ip_per_day,
            max_per_ip_per_day=settings.sandbox_max_per_ip_per_day,
            retention=timedelta(hours=settings.sandbox_retention_hours),
        )


def _plural(count: int, word: str, words: str) -> str:
    return f"{count} {word if count == 1 else words}"


async def open_sandbox(
    session: AsyncSession,
    *,
    client_ip: str,
    now: datetime,
    limits: SandboxLimits,
    master: MasterData,
) -> tuple[Tenant, User]:
    """A new sandbox tenant and its admin. The caller commits.

    Raises `SandboxRefusedError` when the address opened its daily number already.
    """
    ip = client_ip[:64]
    opened = await session.scalar(
        select(func.count())
        .select_from(Tenant)
        .where(Tenant.created_from_ip == ip, Tenant.created_at >= day_start(now))
    )
    if (opened or 0) >= limits.max_per_ip_per_day:
        raise SandboxRefusedError(
            f"This address has opened {_plural(limits.max_per_ip_per_day, 'sandbox', 'sandboxes')}"
            " today, the most it may. Try again after 00:00 UTC."
        )

    token = secrets.token_hex(8)
    tenant = Tenant(
        name=f"{SANDBOX_PREFIX}{token}",
        created_at=now,
        expires_at=now + limits.retention,
        created_from_ip=ip,
    )
    session.add(tenant)
    await session.flush()
    user = User(
        tenant_id=tenant.id, email=f"visitor-{token}@{SANDBOX_EMAIL_DOMAIN}", role=Role.ADMIN
    )
    session.add(user)
    await session.flush()
    await import_master_data(session, tenant.id, master)
    return tenant, user


async def upload_refusal(
    session: AsyncSession, tenant_id: uuid.UUID, *, now: datetime, limits: SandboxLimits
) -> str | None:
    """Why one more file may not go into this sandbox, or None if it may."""
    tenant = await session.get(Tenant, tenant_id)
    if tenant is None or tenant.expires_at is None:
        return None  # not a sandbox
    held = await session.scalar(
        select(func.count()).select_from(Document).where(Document.tenant_id == tenant.id)
    )
    if (held or 0) >= limits.max_files:
        most = _plural(limits.max_files, "file", "files")
        return f"A sandbox holds at most {most}, and this one is full."
    # Across this address's sandboxes: the files uploaded into them today.
    today = await session.scalar(
        select(func.count())
        .select_from(Document)
        .join(Tenant, Tenant.id == Document.tenant_id)
        .where(
            Tenant.created_from_ip == tenant.created_from_ip,
            Document.created_at >= day_start(now),
        )
    )
    if (today or 0) >= limits.max_files_per_ip_per_day:
        most = _plural(limits.max_files_per_ip_per_day, "file", "files")
        return (
            f"Sandboxes from this address took {most} today, the most they may. "
            "Try again after 00:00 UTC."
        )
    return None


# Every table that holds a tenant's rows, children before parents. `llm_calls` is left
# out on purpose: the spend ledger keeps a deleted sandbox's calls.
TENANT_TABLES: tuple[type[Base], ...] = (
    Correction,
    AuditEvent,
    Job,
    Extraction,
    Document,
    PurchaseOrderLine,
    PurchaseOrder,
    Supplier,
    WebSession,
    ApiKey,
    User,
)


async def delete_expired_sandboxes(
    sessions: async_sessionmaker[AsyncSession], storage: Storage, *, now: datetime
) -> list[str]:
    """Delete every sandbox whose `expires_at` has passed; returns their names.

    Per sandbox: its stored files first, then its rows and the tenant in one
    transaction. If anything fails halfway, the tenant is still there and the next run
    finishes the job; deleting a file that is already gone is not an error. Tenants
    without `expires_at` (the demo, every normal tenant) are never touched.
    """
    async with sessions() as session:
        expired = (
            await session.execute(
                select(Tenant.id, Tenant.name)
                .where(Tenant.expires_at.is_not(None), Tenant.expires_at <= now)
                .order_by(Tenant.expires_at)
            )
        ).all()
    deleted: list[str] = []
    for tenant_id, name in expired:
        for stored in await storage.list_objects(tenant_documents_prefix(tenant_id)):
            await storage.delete(stored.key)
        async with sessions() as session:
            for table in TENANT_TABLES:
                tenant_column = table.__table__.c.tenant_id
                await session.execute(delete(table).where(tenant_column == tenant_id))
            await session.execute(
                delete(Tenant).where(Tenant.id == tenant_id, Tenant.expires_at.is_not(None))
            )
            await session.commit()
        logger.info("deleted expired sandbox", extra={"fields": {"tenant": name}})
        deleted.append(name)
    return deleted
