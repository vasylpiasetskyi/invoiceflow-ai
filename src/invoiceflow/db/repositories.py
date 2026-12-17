"""Tenant-scoped data access.

A repository is built with a tenant id and every query filters by it, so a query on
tenant data without `tenant_id` cannot be written by accident. Code outside this module
does not query tenant-owned tables directly.
"""

import uuid
from collections.abc import Collection

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from invoiceflow.db.models import Document, Job, JobKind


class DocumentRepository:
    def __init__(self, session: AsyncSession, tenant_id: uuid.UUID) -> None:
        self._session = session
        self.tenant_id = tenant_id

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
