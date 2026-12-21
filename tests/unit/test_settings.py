from collections.abc import Iterator
from decimal import Decimal

import pytest
from pydantic import ValidationError

from invoiceflow.checks import CheckSettings
from invoiceflow.settings import Settings, get_settings

REQUIRED_ENV = {
    "DATABASE_URL": "postgresql+psycopg://app:db-secret@localhost:5432/invoiceflow",
    "S3_BUCKET": "invoices",
    "S3_ACCESS_KEY": "access-secret",
    "S3_SECRET_KEY": "s3-secret",
    "LLM_BASE_URL": "http://localhost:11434/v1",
    "LLM_MODEL": "qwen3.5:9b",
}
OPTIONAL_ENV = [
    "S3_ENDPOINT_URL",
    "S3_REGION",
    "LLM_PROVIDER",
    "LLM_API_KEY",
    "LOG_LEVEL",
    "READINESS_TIMEOUT_SECONDS",
    "LLM_TIMEOUT_SECONDS",
    "JOB_VISIBILITY_SECONDS",
    "CHECK_AMOUNT_TOLERANCE",
    "CHECK_MAX_INVOICE_AGE_DAYS",
    "CHECK_MAX_PAYMENT_TERM_DAYS",
    "LLM_DAILY_SPEND_CAP_USD",
    "SANDBOX_RETENTION_HOURS",
]


@pytest.fixture(autouse=True)
def clean_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Start every test from the required values only, ignoring the real shell env."""
    for name in OPTIONAL_ENV:
        monkeypatch.delenv(name, raising=False)
    for name, value in REQUIRED_ENV.items():
        monkeypatch.setenv(name, value)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def load() -> Settings:
    return Settings(_env_file=None)  # type: ignore[call-arg]  # never read a local .env in tests


def test_loads_required_values_and_defaults() -> None:
    settings = load()

    assert settings.s3_bucket == "invoices"
    assert settings.llm_model == "qwen3.5:9b"
    assert settings.llm_provider == "openai_compatible"
    assert settings.s3_endpoint_url is None
    assert settings.s3_region == "us-east-1"
    assert settings.llm_api_key is None
    assert settings.log_level == "INFO"
    assert settings.readiness_timeout_seconds == 2.0
    assert settings.llm_daily_spend_cap_usd is None


def test_the_daily_spend_cap_is_an_exact_amount(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LLM_DAILY_SPEND_CAP_USD", "0.10")
    assert load().llm_daily_spend_cap_usd == Decimal("0.10")

    monkeypatch.setenv("LLM_DAILY_SPEND_CAP_USD", "-1")
    with pytest.raises(ValidationError):
        load()


@pytest.mark.parametrize("value", ["0", "23", "169"])
def test_sandbox_retention_is_one_to_seven_days(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    # Under a day, cleanup would delete today's sandboxes and reset the per-address count.
    monkeypatch.setenv("SANDBOX_RETENTION_HOURS", value)

    with pytest.raises(ValidationError, match="sandbox_retention_hours"):
        load()


@pytest.mark.parametrize("value", ["0", "-1", "31"])
def test_readiness_timeout_out_of_range_fails(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv("READINESS_TIMEOUT_SECONDS", value)

    with pytest.raises(ValidationError, match="readiness_timeout_seconds"):
        load()


def test_secret_values_are_readable_on_purpose() -> None:
    settings = load()

    assert settings.database_url.get_secret_value() == REQUIRED_ENV["DATABASE_URL"]
    assert settings.s3_secret_key.get_secret_value() == "s3-secret"


@pytest.mark.parametrize("name", sorted(REQUIRED_ENV))
def test_missing_required_value_fails(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    monkeypatch.delenv(name)

    with pytest.raises(ValidationError, match=name.lower()):
        load()


@pytest.mark.parametrize("name", ["S3_BUCKET", "LLM_BASE_URL", "LLM_MODEL"])
def test_empty_required_value_fails(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    monkeypatch.setenv(name, "")

    with pytest.raises(ValidationError, match=name.lower()):
        load()


def test_secrets_are_hidden_in_repr_and_dump() -> None:
    settings = load()
    text = repr(settings) + str(settings.model_dump())

    for secret in ("db-secret", "access-secret", "s3-secret"):
        assert secret not in text


@pytest.mark.parametrize("name", ["LLM_API_KEY", "S3_ENDPOINT_URL"])
def test_empty_optional_value_means_not_set(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    monkeypatch.setenv(name, "")

    assert getattr(load(), name.lower()) is None


def test_unknown_provider_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LLM_PROVIDER", "something_else")

    with pytest.raises(ValidationError, match="llm_provider"):
        load()


def test_trailing_slash_is_removed_from_urls(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LLM_BASE_URL", "http://localhost:11434/v1/")
    monkeypatch.setenv("S3_ENDPOINT_URL", "http://localhost:9000/")

    settings = load()

    assert settings.llm_base_url == "http://localhost:11434/v1"
    assert settings.s3_endpoint_url == "http://localhost:9000"


def test_get_settings_is_cached() -> None:
    assert get_settings() is get_settings()


def test_job_lock_must_outlast_two_llm_calls(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LLM_TIMEOUT_SECONDS", "200")
    monkeypatch.setenv("JOB_VISIBILITY_SECONDS", "400")

    with pytest.raises(ValidationError, match="JOB_VISIBILITY_SECONDS must be longer"):
        load()

    monkeypatch.setenv("JOB_VISIBILITY_SECONDS", "401")
    assert load().job_visibility_seconds == 401


def test_check_limits_come_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    assert load().check_settings() == CheckSettings()  # same defaults in both places

    monkeypatch.setenv("CHECK_AMOUNT_TOLERANCE", "0.05")
    monkeypatch.setenv("CHECK_MAX_INVOICE_AGE_DAYS", "90")
    monkeypatch.setenv("CHECK_MAX_PAYMENT_TERM_DAYS", "30")

    assert load().check_settings() == CheckSettings(
        amount_tolerance=Decimal("0.05"), max_invoice_age_days=90, max_payment_term_days=30
    )
