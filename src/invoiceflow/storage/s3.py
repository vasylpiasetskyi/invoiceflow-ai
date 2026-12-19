"""S3 storage. Works with any S3-compatible service (MinIO, AWS S3, ...)."""

import asyncio
from collections.abc import Callable
from typing import TYPE_CHECKING

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from invoiceflow.settings import StorageSettings
from invoiceflow.storage.base import ObjectNotFoundError, StorageError, StoredObject

if TYPE_CHECKING:
    from mypy_boto3_s3 import S3Client

_NOT_FOUND_CODES = frozenset({"NoSuchKey", "404", "NotFound"})


def create_s3_client(
    settings: StorageSettings,
    *,
    timeout_seconds: float = 10.0,
    max_attempts: int = 3,
    endpoint_url: str | None = None,
) -> "S3Client":
    """An S3 client. `endpoint_url` overrides the settings' endpoint (used for presigning)."""
    endpoint = endpoint_url or settings.s3_endpoint_url
    config = Config(
        connect_timeout=timeout_seconds,
        read_timeout=timeout_seconds,
        retries={"max_attempts": max_attempts, "mode": "standard"},
        # Path-style URLs (endpoint/bucket/key) work with MinIO and other S3-compatible
        # services; AWS S3 (no custom endpoint) keeps its default addressing.
        s3={"addressing_style": "path"} if endpoint else {},
        # SigV4 for presigned URLs on every service (MinIO rejects the old V2 signatures).
        signature_version="s3v4",
    )
    return boto3.client(
        "s3",
        endpoint_url=endpoint,
        region_name=settings.s3_region,
        aws_access_key_id=settings.s3_access_key.get_secret_value(),
        aws_secret_access_key=settings.s3_secret_key.get_secret_value(),
        config=config,
    )


class S3Storage:
    """`Storage` over boto3. boto3 blocks, so each call runs in a worker thread.

    `presign_client` signs download URLs. It differs from `client` when the app reaches
    storage at an internal address (http://minio:9000 inside Docker) that browsers and
    Postman cannot reach: a presigned URL is only valid for the host it was signed for.
    """

    def __init__(
        self, client: "S3Client", bucket: str, *, presign_client: "S3Client | None" = None
    ) -> None:
        self._client = client
        self._presign_client = presign_client or client
        self._bucket = bucket

    @classmethod
    def from_settings(cls, settings: StorageSettings) -> "S3Storage":
        client = create_s3_client(settings)
        presign_client = None
        if settings.s3_public_endpoint_url:
            presign_client = create_s3_client(
                settings, endpoint_url=settings.s3_public_endpoint_url
            )
        return cls(client, settings.s3_bucket, presign_client=presign_client)

    def close(self) -> None:
        self._client.close()
        if self._presign_client is not self._client:
            self._presign_client.close()

    async def put(self, key: str, data: bytes, *, content_type: str) -> None:
        await self._call(
            lambda: self._client.put_object(
                Bucket=self._bucket, Key=key, Body=data, ContentType=content_type
            )
        )

    async def get(self, key: str) -> bytes:
        def read() -> bytes:
            response = self._client.get_object(Bucket=self._bucket, Key=key)
            with response["Body"] as body:
                return body.read()

        return await self._call(read, key=key)

    async def delete(self, key: str) -> None:
        await self._call(lambda: self._client.delete_object(Bucket=self._bucket, Key=key))

    async def list_objects(self, prefix: str) -> list[StoredObject]:
        def list_all() -> list[StoredObject]:
            paginator = self._client.get_paginator("list_objects_v2")
            return [
                StoredObject(key=item["Key"], size=item["Size"], last_modified=item["LastModified"])
                for page in paginator.paginate(Bucket=self._bucket, Prefix=prefix)
                for item in page.get("Contents", [])
            ]

        return await self._call(list_all)

    async def presigned_url(self, key: str, *, expires_in: int) -> str:
        # Signing is local: no request goes to the storage service.
        return self._presign_client.generate_presigned_url(
            "get_object", Params={"Bucket": self._bucket, "Key": key}, ExpiresIn=expires_in
        )

    async def _call[T](self, fn: Callable[[], T], *, key: str | None = None) -> T:
        """Run a blocking boto3 call in a thread and map its errors to storage errors."""
        try:
            return await asyncio.to_thread(fn)
        except ClientError as exc:
            code = exc.response.get("Error", {}).get("Code", "unknown")
            if key is not None and code in _NOT_FOUND_CODES:
                raise ObjectNotFoundError(key) from exc
            raise StorageError(f"storage request failed ({code})") from exc
        except BotoCoreError as exc:
            raise StorageError(f"cannot reach storage ({type(exc).__name__})") from exc
