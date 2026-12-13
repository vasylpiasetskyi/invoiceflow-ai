"""Real probe classes against fakes: mock HTTP transport, botocore Stubber, closed local port."""

from collections.abc import Iterator

import httpx
import pytest
from botocore.stub import Stubber

from invoiceflow.db.session import create_engine
from invoiceflow.health.probes import DatabaseProbe, LLMProbe, ProbeError, StorageProbe
from invoiceflow.settings import Settings
from invoiceflow.storage.s3 import create_s3_client

pytestmark = pytest.mark.anyio

MODELS_OK = {"object": "list", "data": [{"id": "qwen3.5:9b"}, {"id": "qwen3.5:4b"}]}


def llm_probe(handler: httpx.MockTransport, api_key: str | None = None) -> LLMProbe:
    client = httpx.AsyncClient(transport=handler)
    return LLMProbe(client, "http://llm.test/v1", "qwen3.5:9b", api_key)


# --- LLM ---------------------------------------------------------------------


async def test_llm_probe_passes_when_model_is_listed() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=MODELS_OK)

    await llm_probe(httpx.MockTransport(handler)).check()

    assert str(seen[0].url) == "http://llm.test/v1/models"
    assert "authorization" not in seen[0].headers  # no key configured, none sent


async def test_llm_probe_sends_api_key_when_configured() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=MODELS_OK)

    await llm_probe(httpx.MockTransport(handler), api_key="sk-test").check()

    assert seen[0].headers["authorization"] == "Bearer sk-test"


async def test_llm_probe_fails_when_model_is_not_pulled() -> None:
    other = {"data": [{"id": "llama3:8b"}]}
    probe = llm_probe(httpx.MockTransport(lambda _: httpx.Response(200, json=other)))

    with pytest.raises(ProbeError, match=r"model 'qwen3\.5:9b' is not available"):
        await probe.check()


async def test_llm_probe_fails_on_http_error_status() -> None:
    probe = llm_probe(httpx.MockTransport(lambda _: httpx.Response(401)))

    with pytest.raises(ProbeError, match="HTTP 401"):
        await probe.check()


@pytest.mark.parametrize("body", [b"not json", b"{}", b'{"data": "x"}', b'{"data": [{}]}'])
async def test_llm_probe_fails_on_unexpected_body(body: bytes) -> None:
    probe = llm_probe(httpx.MockTransport(lambda _: httpx.Response(200, content=body)))

    with pytest.raises(ProbeError, match="unexpected /models response"):
        await probe.check()


async def test_llm_probe_fails_when_endpoint_is_unreachable() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    with pytest.raises(ProbeError, match="cannot reach LLM endpoint"):
        await llm_probe(httpx.MockTransport(handler)).check()


# --- Storage -----------------------------------------------------------------


@pytest.fixture
def stubbed_s3(settings: Settings) -> Iterator[tuple[StorageProbe, Stubber]]:
    client = create_s3_client(settings, max_attempts=1)
    with Stubber(client) as stubber:
        yield StorageProbe(client, "invoices"), stubber
        stubber.assert_no_pending_responses()


async def test_storage_probe_passes_when_bucket_exists(
    stubbed_s3: tuple[StorageProbe, Stubber],
) -> None:
    probe, stubber = stubbed_s3
    stubber.add_response("head_bucket", {}, {"Bucket": "invoices"})

    await probe.check()


@pytest.mark.parametrize(
    ("code", "status", "message"),
    [
        ("404", 404, "bucket 'invoices' does not exist"),
        ("403", 403, "access denied to bucket 'invoices'"),
        ("500", 500, "storage error 500"),
    ],
)
async def test_storage_probe_maps_client_errors(
    stubbed_s3: tuple[StorageProbe, Stubber], code: str, status: int, message: str
) -> None:
    probe, stubber = stubbed_s3
    stubber.add_client_error("head_bucket", service_error_code=code, http_status_code=status)

    with pytest.raises(ProbeError, match=message):
        await probe.check()


async def test_storage_probe_fails_when_endpoint_is_unreachable(settings: Settings) -> None:
    # settings point S3 at 127.0.0.1:1, where nothing listens.
    client = create_s3_client(settings, timeout_seconds=1, max_attempts=1)

    with pytest.raises(ProbeError, match="cannot reach storage endpoint"):
        await StorageProbe(client, "invoices").check()


# --- Database ----------------------------------------------------------------


async def test_database_probe_fails_without_leaking_the_url(settings: Settings) -> None:
    # settings point the DB at 127.0.0.1:1, where nothing listens.
    engine = create_engine(settings)
    try:
        with pytest.raises(ProbeError) as exc_info:
            await DatabaseProbe(engine).check()
    finally:
        await engine.dispose()

    assert str(exc_info.value) == "cannot connect to database"
    assert "db-secret" not in str(exc_info.value)
