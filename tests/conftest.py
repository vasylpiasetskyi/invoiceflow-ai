import pytest
from pydantic import SecretStr

from invoiceflow.settings import Settings


@pytest.fixture
def anyio_backend() -> str:
    """Async tests run on asyncio only (the app does not support trio)."""
    return "asyncio"


@pytest.fixture
def settings() -> Settings:
    """Settings built in code, independent of the shell env and any local .env file."""
    return Settings(
        _env_file=None,  # type: ignore[call-arg]
        database_url=SecretStr("postgresql+psycopg://app:db-secret@127.0.0.1:1/invoiceflow"),
        s3_endpoint_url="http://127.0.0.1:1",
        s3_bucket="invoices",
        s3_access_key=SecretStr("test-access"),
        s3_secret_key=SecretStr("test-secret"),
        llm_base_url="http://llm.test/v1",
        llm_model="qwen3.5:9b",
        readiness_timeout_seconds=0.5,
    )
