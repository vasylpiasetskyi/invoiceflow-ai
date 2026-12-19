"""Shared helpers for integration tests."""

import asyncio
import uuid
from collections.abc import Sequence
from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from invoiceflow.auth.keys import NewKey
from invoiceflow.auth.users import create_user
from invoiceflow.db.models import Role
from invoiceflow.documents.upload import UploadLimits, upload_document
from invoiceflow.llm.base import JsonSchema, LLMResponse, Message
from invoiceflow.llm.fake import reply
from invoiceflow.storage.memory import MemoryStorage
from tests.answers import text
from tests.pdfs import make_text_pdf

Sessions = async_sessionmaker[AsyncSession]


@dataclass(frozen=True)
class TestUser:
    __test__ = False  # not a test class, despite the name

    key: NewKey
    user_id: uuid.UUID
    tenant_id: uuid.UUID

    @property
    def headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.key.key}"}


async def new_user(
    sessions: Sessions, email: str, role: Role = Role.ADMIN, tenant: str = "acme"
) -> TestUser:
    async with sessions() as session:
        user, key = await create_user(session, email=email, role=role, tenant_name=tenant)
        await session.commit()
    return TestUser(key=key, user_id=user.id, tenant_id=user.tenant_id)


async def queue_document(
    sessions: Sessions,
    storage: MemoryStorage,
    user: TestUser,
    *,
    title: str = "1612",
    data: bytes | None = None,
    max_attempts: int = 5,
) -> uuid.UUID:
    pdf = data if data is not None else make_text_pdf(["INVOICE", f"Invoice number: {title}"])
    async with sessions() as session:
        result = await upload_document(
            session,
            storage,
            tenant_id=user.tenant_id,
            user_id=user.user_id,
            data=pdf,
            filename="invoice.pdf",
            limits=UploadLimits(max_bytes=5_000_000, max_pages=10, job_max_attempts=max_attempts),
        )
    return result.document.id


class AnswerProvider:
    """Answers every call with a valid invoice, after a short pause."""

    model = "fake-model"

    def __init__(self, delay: float = 0.0) -> None:
        self.delay = delay
        self.calls = 0

    async def complete(
        self,
        messages: Sequence[Message],
        *,
        json_schema: JsonSchema | None = None,
        schema_name: str = "output",
    ) -> LLMResponse:
        self.calls += 1
        await asyncio.sleep(self.delay)
        return reply(text())

    async def aclose(self) -> None:
        pass


class GatedProvider(AnswerProvider):
    """Holds its answer until the test releases it."""

    def __init__(self, invoice_number: str = "1612") -> None:
        super().__init__()
        self.invoice_number = invoice_number
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def complete(
        self,
        messages: Sequence[Message],
        *,
        json_schema: JsonSchema | None = None,
        schema_name: str = "output",
    ) -> LLMResponse:
        self.calls += 1
        self.started.set()
        await self.release.wait()
        return reply(text(invoice_number=self.invoice_number))
