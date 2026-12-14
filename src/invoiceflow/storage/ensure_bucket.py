"""Create the storage bucket if it does not exist. Safe to run many times.

Run as a one-off step before the app starts (Docker Compose does this):
    python -m invoiceflow.storage.ensure_bucket

Waits for the S3 endpoint to come up, so it can start together with the storage service.
Uses only the S3 API, so it works with MinIO, AWS S3 or any S3-compatible service.
"""

import logging
import sys
import time
from typing import TYPE_CHECKING

from botocore.exceptions import BotoCoreError, ClientError

from invoiceflow.logs import configure_logging
from invoiceflow.settings import StorageSettings
from invoiceflow.storage.s3 import create_s3_client

if TYPE_CHECKING:
    from mypy_boto3_s3 import S3Client

logger = logging.getLogger(__name__)


def ensure_bucket(client: "S3Client", bucket: str, region: str) -> bool:
    """Create `bucket` if missing. Returns True if it was created."""
    try:
        client.head_bucket(Bucket=bucket)
        return False
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") not in ("404", "NoSuchBucket"):
            raise
    if region == "us-east-1":
        # AWS rejects an explicit LocationConstraint for its default region.
        client.create_bucket(Bucket=bucket)
    else:
        client.create_bucket(
            Bucket=bucket,
            CreateBucketConfiguration={"LocationConstraint": region},  # type: ignore[typeddict-item]
        )
    return True


def wait_and_ensure_bucket(
    client: "S3Client",
    bucket: str,
    region: str,
    *,
    wait_seconds: float = 60.0,
    interval_seconds: float = 1.0,
) -> bool:
    """Retry while the endpoint is unreachable, then ensure the bucket exists."""
    deadline = time.monotonic() + wait_seconds
    while True:
        try:
            return ensure_bucket(client, bucket, region)
        except BotoCoreError as exc:  # connection errors: storage not up yet
            if time.monotonic() >= deadline:
                raise
            logger.info("storage not reachable yet (%s), retrying", type(exc).__name__)
            time.sleep(interval_seconds)


def main() -> int:
    configure_logging("INFO")
    settings = StorageSettings()  # pyright: ignore[reportCallIssue]  # values come from the environment
    client = create_s3_client(settings, timeout_seconds=5, max_attempts=1)
    try:
        created = wait_and_ensure_bucket(client, settings.s3_bucket, settings.s3_region)
    except (BotoCoreError, ClientError) as exc:
        logger.error("bucket setup failed: %s", type(exc).__name__)
        return 1
    logger.info("bucket '%s' %s", settings.s3_bucket, "created" if created else "already exists")
    return 0


if __name__ == "__main__":
    sys.exit(main())
