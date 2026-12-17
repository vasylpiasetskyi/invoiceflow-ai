"""S3Storage against a real MinIO server. Each test gets its own empty bucket."""

import asyncio
import uuid
from collections.abc import Iterator

import httpx
import pytest

from invoiceflow.settings import StorageSettings
from invoiceflow.storage.base import StorageError
from invoiceflow.storage.ensure_bucket import ensure_bucket
from invoiceflow.storage.s3 import S3Storage, create_s3_client
from tests.storage_contract import PDF, StorageContract


@pytest.fixture
def bucket_settings(minio_settings: StorageSettings) -> StorageSettings:
    settings = minio_settings.model_copy(update={"s3_bucket": f"test-{uuid.uuid4().hex[:12]}"})
    client = create_s3_client(settings)
    try:
        ensure_bucket(client, settings.s3_bucket, settings.s3_region)
    finally:
        client.close()
    return settings


@pytest.fixture
def storage(bucket_settings: StorageSettings) -> Iterator[S3Storage]:
    storage = S3Storage.from_settings(bucket_settings)
    yield storage
    storage.close()


class TestS3Storage(StorageContract):
    pass


@pytest.mark.anyio
async def test_presigned_url_downloads_without_credentials(storage: S3Storage) -> None:
    await storage.put("documents/a", b"%PDF-1.7 body", content_type=PDF)
    url = await storage.presigned_url("documents/a", expires_in=60)

    async with httpx.AsyncClient() as http:
        response = await http.get(url)

    assert response.status_code == 200
    assert response.content == b"%PDF-1.7 body"
    assert response.headers["content-type"] == PDF


@pytest.mark.anyio
async def test_presigned_url_stops_working_after_it_expires(storage: S3Storage) -> None:
    await storage.put("documents/a", b"x", content_type=PDF)
    url = await storage.presigned_url("documents/a", expires_in=1)

    await asyncio.sleep(2)
    async with httpx.AsyncClient() as http:
        response = await http.get(url)

    assert response.status_code == 403


@pytest.mark.anyio
async def test_presigned_url_signed_for_the_public_endpoint_works_there(
    bucket_settings: StorageSettings,
) -> None:
    # The container is reachable as both localhost and 127.0.0.1: the app talks to one
    # name and signs for the other, as it does with http://minio:9000 inside Compose.
    internal = bucket_settings.s3_endpoint_url
    assert internal is not None
    public = internal.replace("localhost", "127.0.0.1")
    if public == internal:
        public = internal.replace("127.0.0.1", "localhost")
    assert public != internal, "expected the container on localhost or 127.0.0.1"
    storage = S3Storage.from_settings(
        bucket_settings.model_copy(update={"s3_public_endpoint_url": public})
    )
    try:
        await storage.put("documents/a", b"x", content_type=PDF)
        url = await storage.presigned_url("documents/a", expires_in=60)
        async with httpx.AsyncClient() as http:
            response = await http.get(url)
    finally:
        storage.close()

    assert url.startswith(public)
    assert response.status_code == 200
    assert response.content == b"x"


@pytest.mark.anyio
async def test_a_missing_bucket_is_a_storage_error_not_a_missing_object(
    minio_settings: StorageSettings,
) -> None:
    storage = S3Storage.from_settings(minio_settings.model_copy(update={"s3_bucket": "absent"}))
    try:
        with pytest.raises(StorageError, match="NoSuchBucket"):
            await storage.get("documents/a")
    finally:
        storage.close()
