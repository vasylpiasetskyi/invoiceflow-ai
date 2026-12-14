"""S3 client factory. Works with any S3-compatible service (MinIO, AWS S3, ...)."""

from typing import TYPE_CHECKING

import boto3
from botocore.config import Config

from invoiceflow.settings import StorageSettings

if TYPE_CHECKING:
    from mypy_boto3_s3 import S3Client


def create_s3_client(
    settings: StorageSettings, *, timeout_seconds: float = 10.0, max_attempts: int = 3
) -> "S3Client":
    config = Config(
        connect_timeout=timeout_seconds,
        read_timeout=timeout_seconds,
        retries={"max_attempts": max_attempts, "mode": "standard"},
        # Path-style URLs (endpoint/bucket/key) work with MinIO and other S3-compatible
        # services; AWS S3 (no custom endpoint) keeps its default addressing.
        s3={"addressing_style": "path"} if settings.s3_endpoint_url else {},
    )
    return boto3.client(
        "s3",
        endpoint_url=settings.s3_endpoint_url,
        region_name=settings.s3_region,
        aws_access_key_id=settings.s3_access_key.get_secret_value(),
        aws_secret_access_key=settings.s3_secret_key.get_secret_value(),
        config=config,
    )
