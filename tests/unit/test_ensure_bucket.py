from collections.abc import Iterator
from typing import TYPE_CHECKING, Any

import pytest
from botocore.exceptions import ClientError, EndpointConnectionError
from botocore.stub import Stubber

from invoiceflow.settings import Settings
from invoiceflow.storage.ensure_bucket import ensure_bucket, wait_and_ensure_bucket
from invoiceflow.storage.s3 import create_s3_client

if TYPE_CHECKING:
    from mypy_boto3_s3 import S3Client


@pytest.fixture
def stubbed(settings: Settings) -> Iterator[tuple["S3Client", Stubber]]:
    client = create_s3_client(settings, max_attempts=1)
    with Stubber(client) as stubber:
        yield client, stubber
        stubber.assert_no_pending_responses()


def test_existing_bucket_is_left_alone(stubbed: tuple["S3Client", Stubber]) -> None:
    client, stubber = stubbed
    stubber.add_response("head_bucket", {}, {"Bucket": "invoices"})

    assert ensure_bucket(client, "invoices", "us-east-1") is False


def test_missing_bucket_is_created(stubbed: tuple["S3Client", Stubber]) -> None:
    client, stubber = stubbed
    stubber.add_client_error("head_bucket", service_error_code="404", http_status_code=404)
    stubber.add_response("create_bucket", {}, {"Bucket": "invoices"})

    assert ensure_bucket(client, "invoices", "us-east-1") is True


def test_other_regions_send_a_location_constraint(stubbed: tuple["S3Client", Stubber]) -> None:
    client, stubber = stubbed
    stubber.add_client_error("head_bucket", service_error_code="404", http_status_code=404)
    stubber.add_response(
        "create_bucket",
        {},
        {
            "Bucket": "invoices",
            "CreateBucketConfiguration": {"LocationConstraint": "eu-central-1"},
        },
    )

    assert ensure_bucket(client, "invoices", "eu-central-1") is True


def test_access_denied_is_not_treated_as_missing(stubbed: tuple["S3Client", Stubber]) -> None:
    client, stubber = stubbed
    stubber.add_client_error("head_bucket", service_error_code="403", http_status_code=403)

    with pytest.raises(ClientError):
        ensure_bucket(client, "invoices", "us-east-1")


class FlakyClient:
    """Unreachable for the first `failures` calls, then the bucket exists."""

    def __init__(self, failures: int) -> None:
        self.failures = failures
        self.calls = 0

    def head_bucket(self, **_: Any) -> dict[str, Any]:
        self.calls += 1
        if self.calls <= self.failures:
            raise EndpointConnectionError(endpoint_url="http://storage.test")
        return {}


def test_waits_until_storage_is_reachable() -> None:
    client = FlakyClient(failures=2)

    created = wait_and_ensure_bucket(
        client,  # type: ignore[arg-type]
        "invoices",
        "us-east-1",
        wait_seconds=5,
        interval_seconds=0,
    )

    assert created is False
    assert client.calls == 3


def test_gives_up_after_the_wait_time() -> None:
    client = FlakyClient(failures=10**6)

    with pytest.raises(EndpointConnectionError):
        wait_and_ensure_bucket(
            client,  # type: ignore[arg-type]
            "invoices",
            "us-east-1",
            wait_seconds=0.05,
            interval_seconds=0.01,
        )
