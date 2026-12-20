"""Tenant-scoped data access.

A repository is built with a tenant id and every query filters by it, so a query on
tenant data without `tenant_id` cannot be written by accident. Code outside this module
does not query tenant-owned tables directly.
"""

import hashlib
import uuid
from collections.abc import Collection, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any

from sqlalchemy import Select, delete, func, select, tuple_, update
from sqlalchemy.dialects.postgresql import distinct_on
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from invoiceflow.db.models import (
    AuditAction,
    AuditEvent,
    Correction,
    Document,
    DocumentStatus,
    Extraction,
    Job,
    JobKind,
    PurchaseOrder,
    PurchaseOrderLine,
    Supplier,
    User,
)
from invoiceflow.extraction.normalize import normalize_id


@dataclass(frozen=True)
class DocumentFilter:
    status: DocumentStatus | None = None
    created_from: datetime | None = None  # inclusive
    created_to: datetime | None = None  # exclusive


@dataclass(frozen=True)
class Position:
    """Where a page ended, for keyset pagination (newest first)."""

    created_at: datetime
    id: uuid.UUID


class DocumentRepository:
    def __init__(self, session: AsyncSession, tenant_id: uuid.UUID) -> None:
        self._session = session
        self.tenant_id = tenant_id

    async def get(self, document_id: uuid.UUID) -> Document | None:
        return await self._session.scalar(
            select(Document).where(Document.tenant_id == self.tenant_id, Document.id == document_id)
        )

    async def list_page(
        self, filters: DocumentFilter, *, after: Position | None, limit: int
    ) -> list[Document]:
        """Documents newest first, starting after `after`.

        Keyset pagination: a page is "older than the last row seen", so documents
        uploaded meanwhile never shift later pages (no duplicates, no gaps).
        """
        query = self._filtered(filters)
        if after is not None:
            query = query.where(
                tuple_(Document.created_at, Document.id) < tuple_(after.created_at, after.id)
            )
        query = query.order_by(Document.created_at.desc(), Document.id.desc()).limit(limit)
        return list(await self._session.scalars(query))

    async def review_page(self, *, after: Position | None, limit: int) -> list[Document]:
        """Documents waiting for review, oldest first (first in, first out), starting
        after `after`. Keyset pagination, like `list_page` in the other direction."""
        query = select(Document).where(
            Document.tenant_id == self.tenant_id,
            Document.status == DocumentStatus.NEEDS_REVIEW,
        )
        if after is not None:
            query = query.where(
                tuple_(Document.created_at, Document.id) > tuple_(after.created_at, after.id)
            )
        query = query.order_by(Document.created_at, Document.id).limit(limit)
        return list(await self._session.scalars(query))

    async def status_counts(self, filters: DocumentFilter) -> dict[DocumentStatus, int]:
        """How many documents of each status match the filters (their status ignored)."""
        query = (
            self._filtered(replace(filters, status=None))
            .with_only_columns(Document.status, func.count())
            .group_by(Document.status)
        )
        rows = await self._session.execute(query)
        return {DocumentStatus(status): count for status, count in rows}

    def _filtered(self, filters: DocumentFilter) -> Select[Document]:
        query = select(Document).where(Document.tenant_id == self.tenant_id)
        if filters.status is not None:
            query = query.where(Document.status == filters.status)
        if filters.created_from is not None:
            query = query.where(Document.created_at >= filters.created_from)
        if filters.created_to is not None:
            query = query.where(Document.created_at < filters.created_to)
        return query

    async def latest_extractions(
        self, document_ids: Sequence[uuid.UUID]
    ) -> dict[uuid.UUID, Extraction]:
        """The newest extraction of each document that has one."""
        if not document_ids:
            return {}
        rows = await self._session.scalars(
            select(Extraction)
            .where(Extraction.tenant_id == self.tenant_id, Extraction.document_id.in_(document_ids))
            .ext(distinct_on(Extraction.document_id))
            .order_by(Extraction.document_id, Extraction.created_at.desc(), Extraction.id.desc())
        )
        return {row.document_id: row for row in rows}

    async def latest_jobs(self, document_ids: Sequence[uuid.UUID]) -> dict[uuid.UUID, Job]:
        """The newest job of each document."""
        if not document_ids:
            return {}
        rows = await self._session.scalars(
            select(Job)
            .where(Job.tenant_id == self.tenant_id, Job.document_id.in_(document_ids))
            .ext(distinct_on(Job.document_id))
            .order_by(Job.document_id, Job.created_at.desc(), Job.id.desc())
        )
        return {row.document_id: row for row in rows}

    async def by_sha256(self, file_sha256: str) -> Document | None:
        return await self._session.scalar(
            select(Document).where(
                Document.tenant_id == self.tenant_id, Document.file_sha256 == file_sha256
            )
        )

    async def add(self, document: Document) -> None:
        """Add a new document without a job (its extraction comes from elsewhere, as in
        the demo seed). The caller commits."""
        if document.tenant_id != self.tenant_id:
            raise ValueError("document belongs to another tenant")
        self._session.add(document)
        await self._session.flush()

    async def add_with_extract_job(self, document: Document, *, max_attempts: int) -> Job:
        """Add a new document and the job that will process it. The caller commits.

        The document is flushed first so the job's foreign key finds it.
        """
        if document.tenant_id != self.tenant_id:
            raise ValueError("document belongs to another tenant")
        self._session.add(document)
        await self._session.flush()
        job = Job(
            tenant_id=self.tenant_id,
            document_id=document.id,
            kind=JobKind.EXTRACT,
            max_attempts=max_attempts,
        )
        self._session.add(job)
        await self._session.flush()
        return job

    async def change_status(
        self,
        document_id: uuid.UUID,
        status: DocumentStatus,
        *,
        action: AuditAction,
        actor_id: uuid.UUID | None = None,
        details: dict[str, Any] | None = None,
        only_from: Collection[DocumentStatus] | None = None,
    ) -> DocumentStatus | None:
        """Change the status and write its audit event, in the caller's transaction.

        The only way a status changes, so every change has its event. The row is locked
        first: of two concurrent changes from the same status, the second sees the first
        one's result. Returns the status before, or None when the document does not
        exist in this tenant or its status is not in `only_from`; then nothing changes.
        """
        before = await self.lock(document_id)
        if before is None or (only_from is not None and before not in only_from):
            return None
        await self._session.execute(
            update(Document)
            .where(Document.tenant_id == self.tenant_id, Document.id == document_id)
            .values(status=status)
            .execution_options(synchronize_session=False)
        )
        self.add_event(
            document_id,
            action,
            status_before=before,
            status_after=status,
            actor_id=actor_id,
            details=details,
        )
        return before

    async def lock(self, document_id: uuid.UUID) -> DocumentStatus | None:
        """Lock the document row until the transaction ends and return its status, or
        None when this tenant has no such document."""
        status = await self._session.scalar(
            select(Document.status)
            .where(Document.tenant_id == self.tenant_id, Document.id == document_id)
            .with_for_update()
        )
        return DocumentStatus(status) if status is not None else None

    def add_event(
        self,
        document_id: uuid.UUID,
        action: AuditAction,
        *,
        status_before: DocumentStatus | None,
        status_after: DocumentStatus,
        actor_id: uuid.UUID | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        """Append an audit event. The caller commits, with the change it records."""
        self._session.add(
            AuditEvent(
                tenant_id=self.tenant_id,
                document_id=document_id,
                actor_id=actor_id,
                action=action,
                status_before=status_before,
                status_after=status_after,
                details=details or {},
            )
        )

    def add_correction(self, correction: Correction) -> None:
        """Add a corrected field. The caller commits, with the review extraction."""
        if correction.tenant_id != self.tenant_id:
            raise ValueError("correction belongs to another tenant")
        self._session.add(correction)

    async def corrections(self, document_id: uuid.UUID) -> list[Correction]:
        """Every field reviewers changed on the document, oldest first."""
        found = await self._session.scalars(
            select(Correction)
            .where(Correction.tenant_id == self.tenant_id, Correction.document_id == document_id)
            .order_by(Correction.created_at, Correction.field)
        )
        return list(found)

    async def events(self, document_id: uuid.UUID) -> list[AuditEvent]:
        """The document's audit trail, oldest first."""
        found = await self._session.scalars(
            select(AuditEvent)
            .where(AuditEvent.tenant_id == self.tenant_id, AuditEvent.document_id == document_id)
            .order_by(AuditEvent.id)
        )
        return list(found)

    async def user_emails(self, user_ids: Collection[uuid.UUID]) -> dict[uuid.UUID, str]:
        """The emails of this tenant's users, to name who did what."""
        if not user_ids:
            return {}
        rows = await self._session.execute(
            select(User.id, User.email).where(
                User.tenant_id == self.tenant_id, User.id.in_(user_ids)
            )
        )
        return {user_id: email for user_id, email in rows}

    def add_extraction(self, extraction: Extraction) -> None:
        """Add a processing run's result. The caller commits."""
        if extraction.tenant_id != self.tenant_id:
            raise ValueError("extraction belongs to another tenant")
        self._session.add(extraction)

    async def lock_supplier(self, supplier_key: str) -> None:
        """Serialize the duplicate check per tenant and supplier, until the transaction ends.

        Without it, two workers saving an invoice and its duplicate at the same time
        would each miss the other. A transaction-level advisory lock is released on
        commit or rollback; it locks no rows.
        """
        digest = hashlib.sha256(f"{self.tenant_id}:{supplier_key}".encode()).digest()
        lock_id = int.from_bytes(digest[:8], "big", signed=True)
        await self._session.execute(select(func.pg_advisory_xact_lock(lock_id)))

    async def invoices_of_supplier(
        self, supplier_key: str, *, exclude: uuid.UUID
    ) -> list[tuple[Document, Extraction]]:
        """Other documents with a successful extraction of this supplier (the newest one
        per document). Uses the (tenant_id, supplier_key) index."""
        latest = (
            select(Extraction)
            .where(
                Extraction.tenant_id == self.tenant_id,
                Extraction.supplier_key == supplier_key,
                Extraction.invoice.is_not(None),
                Extraction.document_id != exclude,
            )
            .ext(distinct_on(Extraction.document_id))
            .order_by(Extraction.document_id, Extraction.created_at.desc(), Extraction.id.desc())
            .subquery()
        )
        found = aliased(Extraction, latest)
        rows = await self._session.execute(
            select(Document, found)
            .join(
                found,
                (found.document_id == Document.id) & (found.tenant_id == Document.tenant_id),
            )
            .where(Document.tenant_id == self.tenant_id)
            .order_by(Document.created_at, Document.id)
        )
        return [(document, extraction) for document, extraction in rows]

    async def known_storage_keys(self, keys: Collection[str]) -> set[str]:
        """Which of `keys` belong to one of this tenant's documents."""
        if not keys:
            return set()
        found = await self._session.scalars(
            select(Document.storage_key).where(
                Document.tenant_id == self.tenant_id, Document.storage_key.in_(keys)
            )
        )
        return set(found)


class MasterDataRepository:
    """The tenant's vendor master: suppliers and purchase orders with their lines."""

    def __init__(self, session: AsyncSession, tenant_id: uuid.UUID) -> None:
        self._session = session
        self.tenant_id = tenant_id

    async def suppliers(self) -> list[Supplier]:
        """Every supplier of the tenant. A vendor master is small enough to load whole."""
        return list(
            await self._session.scalars(
                select(Supplier).where(Supplier.tenant_id == self.tenant_id).order_by(Supplier.code)
            )
        )

    async def purchase_orders(self) -> list[PurchaseOrder]:
        return list(
            await self._session.scalars(
                select(PurchaseOrder)
                .where(PurchaseOrder.tenant_id == self.tenant_id)
                .order_by(PurchaseOrder.po_number)
            )
        )

    async def purchase_order(self, po_number: str) -> PurchaseOrder | None:
        """The PO with this number, written any way `normalize_id` ignores."""
        po_key = normalize_id(po_number)
        if po_key is None:
            return None
        return await self._session.scalar(
            select(PurchaseOrder).where(
                PurchaseOrder.tenant_id == self.tenant_id, PurchaseOrder.po_key == po_key
            )
        )

    async def lines(self, purchase_order_id: uuid.UUID) -> list[PurchaseOrderLine]:
        return list(
            await self._session.scalars(
                select(PurchaseOrderLine)
                .where(
                    PurchaseOrderLine.tenant_id == self.tenant_id,
                    PurchaseOrderLine.purchase_order_id == purchase_order_id,
                )
                .order_by(PurchaseOrderLine.line_no)
            )
        )

    def add(self, row: Supplier | PurchaseOrder | PurchaseOrderLine) -> None:
        """Add a new row of this tenant. The caller flushes or commits."""
        if row.tenant_id != self.tenant_id:
            raise ValueError("row belongs to another tenant")
        self._session.add(row)

    async def delete_lines(self, purchase_order_id: uuid.UUID) -> None:
        await self._session.execute(
            delete(PurchaseOrderLine)
            .where(
                PurchaseOrderLine.tenant_id == self.tenant_id,
                PurchaseOrderLine.purchase_order_id == purchase_order_id,
            )
            .execution_options(synchronize_session=False)
        )
