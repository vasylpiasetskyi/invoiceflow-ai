"""Tenant-scoped data access.

A repository is built with a tenant id and every query filters by it, so a query on
tenant data without `tenant_id` cannot be written by accident. Code outside this module
does not query tenant-owned tables directly.
"""

import uuid
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import Select, delete, select, tuple_, update
from sqlalchemy.dialects.postgresql import distinct_on
from sqlalchemy.ext.asyncio import AsyncSession

from invoiceflow.db.models import (
    Document,
    DocumentStatus,
    Extraction,
    Job,
    JobKind,
    PurchaseOrder,
    PurchaseOrderLine,
    Supplier,
)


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

    async def set_status(self, document_id: uuid.UUID, status: DocumentStatus) -> None:
        await self._session.execute(
            update(Document)
            .where(Document.tenant_id == self.tenant_id, Document.id == document_id)
            .values(status=status)
            .execution_options(synchronize_session=False)
        )

    def add_extraction(self, extraction: Extraction) -> None:
        """Add a processing run's result. The caller commits."""
        if extraction.tenant_id != self.tenant_id:
            raise ValueError("extraction belongs to another tenant")
        self._session.add(extraction)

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
        return await self._session.scalar(
            select(PurchaseOrder).where(
                PurchaseOrder.tenant_id == self.tenant_id, PurchaseOrder.po_number == po_number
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
