import re
import uuid
from datetime import UTC, datetime

import pytest
from pydantic import SecretStr

from invoiceflow.settings import StorageSettings
from invoiceflow.storage.base import (
    DOCUMENTS_PREFIX,
    ObjectNotFoundError,
    StorageError,
    new_document_key,
    tenant_documents_prefix,
)
from invoiceflow.storage.memory import MemoryStorage
from invoiceflow.storage.s3 import S3Storage, create_s3_client
from tests.storage_contract import PDF, StorageContract


class TestMemoryStorage(StorageContract):
    @pytest.fixture
    def storage(self) -> MemoryStorage:
        return MemoryStorage()


def test_document_keys_are_random_uuids_under_the_tenant_prefix() -> None:
    tenant_id = uuid.uuid4()
    keys = {new_document_key(tenant_id) for _ in range(100)}

    assert len(keys) == 100
    for key in keys:
        assert key.startswith(tenant_documents_prefix(tenant_id))
        assert re.fullmatch(rf"{DOCUMENTS_PREFIX}{tenant_id}/[0-9a-f-]{{36}}", key)


@pytest.mark.anyio
async def test_memory_storage_uses_the_given_clock() -> None:
    moment = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
    storage = MemoryStorage(now=lambda: moment)

    await storage.put("documents/a", b"x", content_type=PDF)

    [obj] = await storage.list_objects("")
    assert obj.last_modified == moment
    assert storage.content_type("documents/a") == PDF


def test_memory_content_type_of_a_missing_key_raises() -> None:
    with pytest.raises(ObjectNotFoundError):
        MemoryStorage().content_type("documents/missing")


def _settings(**overrides: str) -> StorageSettings:
    values: dict[str, object] = {
        "s3_endpoint_url": "http://127.0.0.1:1",  # nothing listens on port 1
        "s3_bucket": "invoices",
        "s3_access_key": SecretStr("key"),
        "s3_secret_key": SecretStr("secret-value"),
    }
    values.update(overrides)
    return StorageSettings.model_validate(values)


@pytest.mark.anyio
async def test_s3_unreachable_endpoint_raises_storage_error() -> None:
    client = create_s3_client(_settings(), timeout_seconds=1, max_attempts=1)
    storage = S3Storage(client, "invoices")
    try:
        with pytest.raises(StorageError, match="cannot reach storage"):
            await storage.put("documents/a", b"x", content_type=PDF)
        with pytest.raises(StorageError):
            await storage.get("documents/a")  # a network error is not "not found"
    finally:
        storage.close()


@pytest.mark.anyio
async def test_s3_presigns_with_the_public_endpoint_when_set() -> None:
    storage = S3Storage.from_settings(
        _settings(
            s3_endpoint_url="http://minio:9000", s3_public_endpoint_url="http://localhost:9000/"
        )
    )
    try:
        url = await storage.presigned_url("documents/a", expires_in=300)
    finally:
        storage.close()

    assert url.startswith("http://localhost:9000/invoices/documents/a?")
    assert "X-Amz-Expires=300" in url
    assert "X-Amz-Signature=" in url


@pytest.mark.anyio
async def test_s3_presigns_with_the_endpoint_when_no_public_one() -> None:
    storage = S3Storage.from_settings(_settings(s3_endpoint_url="http://minio:9000"))
    try:
        url = await storage.presigned_url("documents/a", expires_in=60)
    finally:
        storage.close()

    assert url.startswith("http://minio:9000/invoices/documents/a?")
