"""Remove stored files that no document row points to.

An upload stores the file first and inserts the row second. If the process dies in
between, the file stays without a row. This finds such files, tenant by tenant, and
deletes those older than a grace period, so uploads in progress are never touched.
"""

import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from invoiceflow.db.models import Tenant
from invoiceflow.db.repositories import DocumentRepository
from invoiceflow.storage.base import Storage, tenant_documents_prefix

logger = logging.getLogger(__name__)

DEFAULT_GRACE = timedelta(hours=1)


@dataclass
class CleanupReport:
    checked: int = 0
    orphans: list[str] = field(default_factory=list)  # deleted, or found in a dry run


def _utc_now() -> datetime:
    return datetime.now(UTC)


async def cleanup_orphans(
    sessionmaker: async_sessionmaker[AsyncSession],
    storage: Storage,
    *,
    grace: timedelta = DEFAULT_GRACE,
    dry_run: bool = False,
    now: Callable[[], datetime] = _utc_now,
) -> CleanupReport:
    report = CleanupReport()
    cutoff = now() - grace
    async with sessionmaker() as session:
        tenant_ids = list(await session.scalars(select(Tenant.id).order_by(Tenant.id)))
        for tenant_id in tenant_ids:
            objects = await storage.list_objects(tenant_documents_prefix(tenant_id))
            report.checked += len(objects)
            old = [obj.key for obj in objects if obj.last_modified < cutoff]
            known = await DocumentRepository(session, tenant_id).known_storage_keys(old)
            for key in old:
                if key in known:
                    continue
                report.orphans.append(key)
                if not dry_run:
                    await storage.delete(key)
                    logger.info("deleted orphan object %s", key)
    return report
