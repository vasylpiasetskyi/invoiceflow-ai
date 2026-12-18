"""The Postgres job queue: claim with SKIP LOCKED, then finish with a fencing token.

A claim locks one due job to one worker for a visibility timeout and gives it a new
`lock_token`. Every later change of that job (done, retry, dead) checks the token, so a
worker whose lock expired and was taken over by another worker cannot overwrite the
newer result: its change matches no row and raises `LostLockError`.

Times come from the database clock (`now()`), never from the workers' own clocks.
These functions do not commit; the caller commits the job change together with the
document change, so both happen or neither does.
"""

import uuid
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from invoiceflow.db.models import Job, JobStatus


@dataclass(frozen=True)
class ClaimedJob:
    id: uuid.UUID
    tenant_id: uuid.UUID
    document_id: uuid.UUID
    kind: str
    attempts: int  # including this one
    max_attempts: int
    lock_token: uuid.UUID

    @property
    def last_attempt(self) -> bool:
        return self.attempts >= self.max_attempts


class LostLockError(Exception):
    """The job's lock expired and another worker took it over; this result is dropped."""


async def claim_job(session: AsyncSession, *, visibility: timedelta) -> ClaimedJob | None:
    """Lock the next due job, or return None when there is none.

    Due: `queued` with `run_after` passed, or `running` with an expired lock (its worker
    died or is too slow). SKIP LOCKED makes concurrent workers take different jobs
    instead of waiting for each other. This is the only query across tenants: the job
    carries its tenant, and the worker reads the document with it.
    """
    now = func.now()
    token = uuid.uuid4()
    due = (
        select(Job.id)
        .where(
            or_(
                and_(Job.status == JobStatus.QUEUED, Job.run_after <= now),
                and_(Job.status == JobStatus.RUNNING, Job.locked_until <= now),
            )
        )
        .order_by(Job.run_after)
        .limit(1)
        .with_for_update(skip_locked=True)
        .scalar_subquery()
    )
    row = (
        await session.execute(
            update(Job)
            .where(Job.id == due)
            .values(
                status=JobStatus.RUNNING,
                attempts=Job.attempts + 1,
                lock_token=token,
                locked_until=now + visibility,
            )
            .returning(
                Job.id,
                Job.tenant_id,
                Job.document_id,
                Job.kind,
                Job.attempts,
                Job.max_attempts,
            )
            .execution_options(synchronize_session=False)
        )
    ).one_or_none()
    if row is None:
        return None
    return ClaimedJob(
        id=row.id,
        tenant_id=row.tenant_id,
        document_id=row.document_id,
        kind=row.kind,
        attempts=row.attempts,
        max_attempts=row.max_attempts,
        lock_token=token,
    )


async def complete_job(session: AsyncSession, job: ClaimedJob) -> None:
    await _release(session, job, status=JobStatus.DONE, last_error=None)


async def retry_job(
    session: AsyncSession, job: ClaimedJob, *, error: str, delay: timedelta
) -> None:
    await _release(
        session, job, status=JobStatus.QUEUED, last_error=error, run_after=func.now() + delay
    )


async def bury_job(session: AsyncSession, job: ClaimedJob, *, error: str) -> None:
    """Give up on the job: it goes to `dead` (the dead-letter state) with the reason."""
    await _release(session, job, status=JobStatus.DEAD, last_error=error)


async def _release(
    session: AsyncSession, job: ClaimedJob, *, status: JobStatus, **values: Any
) -> None:
    released = await session.scalar(
        update(Job)
        .where(
            Job.id == job.id,
            Job.tenant_id == job.tenant_id,
            Job.status == JobStatus.RUNNING,
            Job.lock_token == job.lock_token,
        )
        .values(status=status, lock_token=None, locked_until=None, **values)
        .returning(Job.id)
        .execution_options(synchronize_session=False)
    )
    if released is None:
        raise LostLockError(f"job {job.id} is no longer locked by this worker")
