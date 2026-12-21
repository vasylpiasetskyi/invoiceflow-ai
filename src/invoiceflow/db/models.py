"""ORM models: tenants, users, API keys, web sessions and failed sign-ins, documents,
extractions, the LLM call ledger, the job queue, the vendor master (suppliers and
purchase orders), the audit log and review corrections.

Every tenant-owned table has `tenant_id`. Rows that point at another tenant-owned row
use a composite foreign key `(tenant_id, <id>)`, so the database itself refuses, for
example, a job whose document belongs to another tenant.
"""

import uuid
from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Identity,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from invoiceflow.db.base import Base


class Role(StrEnum):
    ADMIN = "admin"  # upload, review, manage demo data
    VIEWER = "viewer"  # read only


class DocumentStatus(StrEnum):
    QUEUED = "queued"
    PROCESSING = "processing"
    AUTO_APPROVED = "auto_approved"  # routing found nothing for a person to look at
    NEEDS_REVIEW = "needs_review"  # routing listed reasons; waits for a reviewer
    APPROVED = "approved"  # by a reviewer
    REJECTED = "rejected"  # by a reviewer
    FAILED = "failed"  # could not be processed: the file, or retries used up


class ExtractionSource(StrEnum):
    MODEL = "model"  # the LLM read the PDF
    REVIEW = "review"  # a reviewer corrected the previous extraction


class AuditAction(StrEnum):
    UPLOADED = "uploaded"
    PROCESSING_STARTED = "processing_started"
    ROUTED = "routed"
    RETRY_SCHEDULED = "retry_scheduled"
    FAILED = "failed"
    CORRECTED = "corrected"
    APPROVED = "approved"
    REJECTED = "rejected"


class JobStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    DONE = "done"
    DEAD = "dead"  # gave up: a permanent error, or too many attempts


class JobKind(StrEnum):
    EXTRACT = "extract"  # read the PDF and extract the invoice


def _one_of(column: str, values: type[StrEnum]) -> str:
    listed = ", ".join(f"'{value}'" for value in values)
    return f"{column} IN ({listed})"


def _now() -> Any:
    return func.now()


class Tenant(Base):
    __tablename__ = "tenants"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    name: Mapped[str] = mapped_column(String(100), unique=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_now())
    # Set only for a visitor's sandbox: when it is deleted, and the address that opened
    # it (for the per-address limits). Normal tenants and the demo have neither.
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)
    created_from_ip: Mapped[str | None] = mapped_column(String(64), index=True)


class User(Base):
    __tablename__ = "users"
    __table_args__ = (
        CheckConstraint(_one_of("role", Role), name="role"),
        # Target of composite foreign keys from other tenant-owned tables.
        UniqueConstraint("tenant_id", "id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    # Indexed by the (tenant_id, id) unique constraint.
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id"))
    email: Mapped[str] = mapped_column(String(320), unique=True)  # stored lower-case
    role: Mapped[str] = mapped_column(String(20))
    # argon2id hash for the web sign-in. None: the user has API keys only.
    password_hash: Mapped[str | None] = mapped_column(String(200))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_now())


class ApiKey(Base):
    """A Bearer key. Only its SHA-256 hash is stored; the key is shown once."""

    __tablename__ = "api_keys"
    __table_args__ = (
        ForeignKeyConstraint(["tenant_id", "user_id"], ["users.tenant_id", "users.id"]),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id"), index=True)
    user_id: Mapped[uuid.UUID] = mapped_column(index=True)
    key_hash: Mapped[str] = mapped_column(String(64), unique=True)
    prefix: Mapped[str] = mapped_column(String(16))  # recognisable in lists, not secret
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_now())
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class WebSession(Base):
    """A signed-in browser. The cookie holds a random token; only its SHA-256 is stored."""

    __tablename__ = "web_sessions"
    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "user_id"], ["users.tenant_id", "users.id"], ondelete="CASCADE"
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id"))
    user_id: Mapped[uuid.UUID] = mapped_column(index=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    # Sent back with every form and HTMX request; compared in constant time.
    csrf_token: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_now())
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_now())
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)


class LoginAttempt(Base):
    """A failed sign-in, for the rate limit. Not tenant data: the caller is not known yet."""

    __tablename__ = "login_attempts"
    __table_args__ = (
        Index("ix_login_attempts_email_created_at", "email", "created_at"),
        Index("ix_login_attempts_client_ip_created_at", "client_ip", "created_at"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    email: Mapped[str] = mapped_column(String(320))  # as typed, lower-cased
    client_ip: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_now())


class Document(Base):
    __tablename__ = "documents"
    __table_args__ = (
        CheckConstraint(_one_of("status", DocumentStatus), name="status"),
        CheckConstraint("size_bytes > 0", name="size_positive"),
        CheckConstraint("pages > 0", name="pages_positive"),
        # One document per file and tenant: a re-upload returns the existing one.
        UniqueConstraint("tenant_id", "file_sha256"),
        UniqueConstraint("tenant_id", "id"),
        ForeignKeyConstraint(["tenant_id", "uploaded_by"], ["users.tenant_id", "users.id"]),
        # Newest first, by tenant: the list endpoint's keyset pagination.
        Index("ix_documents_tenant_id_created_at_id", "tenant_id", "created_at", "id"),
        Index("ix_documents_tenant_id_status", "tenant_id", "status"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id"))
    status: Mapped[str] = mapped_column(String(20), default=DocumentStatus.QUEUED)
    file_sha256: Mapped[str] = mapped_column(String(64))
    # Random, never derived from the uploaded file name.
    storage_key: Mapped[str] = mapped_column(String(200), unique=True)
    # For display only; never used as a path or key.
    original_filename: Mapped[str] = mapped_column(String(255))
    size_bytes: Mapped[int] = mapped_column(Integer)
    pages: Mapped[int] = mapped_column(Integer)
    uploaded_by: Mapped[uuid.UUID | None] = mapped_column()
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=_now(), onupdate=_now()
    )


class Extraction(Base):
    """One processing run of a document: the invoice, or why there is none."""

    __tablename__ = "extractions"
    __table_args__ = (
        CheckConstraint(_one_of("source", ExtractionSource), name="source"),
        ForeignKeyConstraint(
            ["tenant_id", "document_id"],
            ["documents.tenant_id", "documents.id"],
            ondelete="CASCADE",
        ),
        Index("ix_extractions_document_id_created_at", "document_id", "created_at"),
        # The duplicate check looks up earlier invoices of the same supplier.
        Index("ix_extractions_tenant_id_supplier_key", "tenant_id", "supplier_key"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id"))
    document_id: Mapped[uuid.UUID] = mapped_column()
    invoice: Mapped[dict[str, Any] | None] = mapped_column(JSONB)  # None when it failed
    error: Mapped[str | None] = mapped_column(Text)
    problems: Mapped[list[str]] = mapped_column(JSONB, default=list)
    model: Mapped[str] = mapped_column(String(100))
    prompt_id: Mapped[str] = mapped_column(String(100))
    attempts: Mapped[int] = mapped_column(Integer)  # LLM calls, including the retry
    input_tokens: Mapped[int] = mapped_column(Integer)
    output_tokens: Mapped[int] = mapped_column(Integer)
    cost_usd: Mapped[Decimal | None] = mapped_column(Numeric(12, 6))  # None: no price
    latency_ms: Mapped[float]
    # Business check results for this invoice (`CheckReport` as JSON); None when the
    # extraction failed.
    checks: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    # Normalized keys the duplicate check compares (see `invoiceflow.checks.invoice_keys`).
    supplier_key: Mapped[str | None] = mapped_column(String(300))
    invoice_number_key: Mapped[str | None] = mapped_column(String(100))
    total: Mapped[Decimal | None] = mapped_column(Numeric(18, 4))
    invoice_date: Mapped[date | None] = mapped_column(Date)
    # Where the invoice came from; a review correction is a new extraction of its own.
    source: Mapped[str] = mapped_column(
        String(20), default=ExtractionSource.MODEL, server_default=ExtractionSource.MODEL
    )
    # The routing decision for this extraction (`Routing` as JSON); None before routing.
    routing: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_now())


class LlmCall(Base):
    """One LLM call the worker made: the ledger the daily spend cap sums.

    Not tenant data, like `LoginAttempt`: it holds counts and cost, never invoice
    content. `tenant_id` and `document_id` say what the call was for, without foreign
    keys, so deleting a tenant or a document (a sandbox, at the end of its day) keeps
    the spend that was already made.
    """

    __tablename__ = "llm_calls"

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=_now(), index=True
    )
    tenant_id: Mapped[uuid.UUID | None] = mapped_column()
    document_id: Mapped[uuid.UUID | None] = mapped_column()
    model: Mapped[str] = mapped_column(String(100))
    prompt_id: Mapped[str] = mapped_column(String(100))
    attempt: Mapped[int] = mapped_column(Integer)  # 1: the answer, 2: its retry
    outcome: Mapped[str] = mapped_column(String(20))  # ok, invalid, truncated
    input_tokens: Mapped[int] = mapped_column(Integer)
    output_tokens: Mapped[int] = mapped_column(Integer)
    cost_usd: Mapped[Decimal | None] = mapped_column(Numeric(12, 6))  # None: no price
    latency_ms: Mapped[float]


class Job(Base):
    """A unit of work in the Postgres queue (claimed with FOR UPDATE SKIP LOCKED)."""

    __tablename__ = "jobs"
    __table_args__ = (
        CheckConstraint(_one_of("status", JobStatus), name="status"),
        CheckConstraint("attempts >= 0", name="attempts_not_negative"),
        CheckConstraint("max_attempts > 0", name="max_attempts_positive"),
        ForeignKeyConstraint(
            ["tenant_id", "document_id"],
            ["documents.tenant_id", "documents.id"],
            ondelete="CASCADE",
        ),
        Index("ix_jobs_document_id", "document_id"),
        # The claim query looks only at jobs that can still run.
        Index(
            "ix_jobs_due",
            "run_after",
            postgresql_where="status IN ('queued', 'running')",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id"))
    document_id: Mapped[uuid.UUID] = mapped_column()
    kind: Mapped[str] = mapped_column(String(50))
    status: Mapped[str] = mapped_column(String(20), default=JobStatus.QUEUED)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    max_attempts: Mapped[int] = mapped_column(Integer)
    run_after: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_now())
    # Set on claim. Finishing checks the token, so a worker whose lock expired and was
    # taken over cannot overwrite the newer result (a fencing token).
    locked_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    lock_token: Mapped[uuid.UUID | None] = mapped_column()
    last_error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=_now(), onupdate=_now()
    )


class Supplier(Base):
    """A supplier in the tenant's vendor master. `code` is the tenant's own vendor number."""

    __tablename__ = "suppliers"
    __table_args__ = (
        UniqueConstraint("tenant_id", "code"),
        UniqueConstraint("tenant_id", "id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id"))
    code: Mapped[str] = mapped_column(String(50))
    name: Mapped[str] = mapped_column(String(255))
    tax_id: Mapped[str | None] = mapped_column(String(50))
    currency: Mapped[str] = mapped_column(String(3))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=_now(), onupdate=_now()
    )


class PurchaseOrder(Base):
    __tablename__ = "purchase_orders"
    __table_args__ = (
        UniqueConstraint("tenant_id", "po_number"),
        UniqueConstraint("tenant_id", "po_key"),
        UniqueConstraint("tenant_id", "id"),
        ForeignKeyConstraint(["tenant_id", "supplier_id"], ["suppliers.tenant_id", "suppliers.id"]),
        Index("ix_purchase_orders_supplier_id", "supplier_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id"))
    po_number: Mapped[str] = mapped_column(String(50))
    # The PO number normalized (`normalize_id`), so `po 2026 07041` on an invoice finds
    # `PO-2026-07041`.
    po_key: Mapped[str] = mapped_column(String(50))
    supplier_id: Mapped[uuid.UUID] = mapped_column()
    order_date: Mapped[date] = mapped_column(Date)
    currency: Mapped[str] = mapped_column(String(3))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=_now(), onupdate=_now()
    )


class PurchaseOrderLine(Base):
    __tablename__ = "purchase_order_lines"
    __table_args__ = (
        UniqueConstraint("purchase_order_id", "line_no"),
        ForeignKeyConstraint(
            ["tenant_id", "purchase_order_id"],
            ["purchase_orders.tenant_id", "purchase_orders.id"],
            ondelete="CASCADE",
        ),
        CheckConstraint("line_no > 0", name="line_no_positive"),
        CheckConstraint("quantity > 0", name="quantity_positive"),
        CheckConstraint("unit_price >= 0", name="unit_price_not_negative"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id"))
    purchase_order_id: Mapped[uuid.UUID] = mapped_column()
    line_no: Mapped[int] = mapped_column(Integer)  # 1-based, in PO order
    description: Mapped[str] = mapped_column(String(500))
    quantity: Mapped[Decimal] = mapped_column(Numeric(14, 4))
    unit_price: Mapped[Decimal] = mapped_column(Numeric(14, 4))


class AuditEvent(Base):
    """One change to a document, written in the same transaction as the change.

    Append-only: the repositories add events and never change or delete them. The id is
    a sequence, so events of one transaction (which share `now()`) keep their order.
    """

    __tablename__ = "audit_events"
    __table_args__ = (
        CheckConstraint(_one_of("action", AuditAction), name="action"),
        ForeignKeyConstraint(
            ["tenant_id", "document_id"],
            ["documents.tenant_id", "documents.id"],
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(["tenant_id", "actor_id"], ["users.tenant_id", "users.id"]),
        Index("ix_audit_events_document_id_id", "document_id", "id"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id"))
    document_id: Mapped[uuid.UUID] = mapped_column()
    actor_id: Mapped[uuid.UUID | None] = mapped_column()  # None: the worker
    action: Mapped[str] = mapped_column(String(30))
    status_before: Mapped[str | None] = mapped_column(String(20))  # None: a new document
    status_after: Mapped[str] = mapped_column(String(20))
    details: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_now())


class Correction(Base):
    """One field a reviewer changed. The corrected invoice itself is the review
    extraction this row points to; these rows keep what changed, by whom, from what."""

    __tablename__ = "corrections"
    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "document_id"],
            ["documents.tenant_id", "documents.id"],
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(["tenant_id", "actor_id"], ["users.tenant_id", "users.id"]),
        Index("ix_corrections_document_id_created_at", "document_id", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id"))
    document_id: Mapped[uuid.UUID] = mapped_column()
    extraction_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("extractions.id", ondelete="CASCADE"), index=True
    )
    actor_id: Mapped[uuid.UUID] = mapped_column()
    field: Mapped[str] = mapped_column(String(50))  # an `Invoice` field name
    old_value: Mapped[Any] = mapped_column(JSONB, nullable=True)  # as JSON; null if empty
    new_value: Mapped[Any] = mapped_column(JSONB, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=_now())
