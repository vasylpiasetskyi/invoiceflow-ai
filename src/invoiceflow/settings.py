"""Application settings, read from environment variables (and `.env` in dev).

Small groups (`DatabaseSettings`, `StorageSettings`, `LLMSettings`) let one-off commands
such as migrations, bucket setup and eval runs work with only the variables they need.
"""

from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Literal, Self

from pydantic import BeforeValidator, Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from invoiceflow.checks.base import CheckSettings

# env_ignore_empty: `LLM_API_KEY=` in .env means "not set", not an empty secret.
_CHECKS = CheckSettings()  # the defaults of the business checks

_CONFIG = SettingsConfigDict(env_file=".env", extra="ignore", env_ignore_empty=True)


def _default_means_none(value: object) -> object:
    """Let an env var say "use the server's default" (an empty value means "not set")."""
    if isinstance(value, str) and value.strip().lower() == "default":
        return None
    return value


def _strip_trailing_slash(value: str | None) -> str | None:
    return value.rstrip("/") if value else value


class DatabaseSettings(BaseSettings):
    """What migrations need."""

    model_config = _CONFIG

    # The URL holds a password, so it is a secret.
    database_url: SecretStr


class StorageSettings(BaseSettings):
    """What bucket setup and the S3 client need."""

    model_config = _CONFIG

    # S3-compatible storage. No endpoint means the provider's default (e.g. AWS S3).
    s3_endpoint_url: str | None = None
    s3_bucket: str = Field(min_length=1)
    s3_access_key: SecretStr
    s3_secret_key: SecretStr
    s3_region: str = "us-east-1"
    # Where browsers and Postman reach storage, if not at S3_ENDPOINT_URL (inside Docker the
    # app uses http://minio:9000, which the host cannot resolve). Used only to sign
    # download URLs. Empty means S3_ENDPOINT_URL.
    s3_public_endpoint_url: str | None = None

    _strip_endpoint = field_validator("s3_endpoint_url", "s3_public_endpoint_url")(
        _strip_trailing_slash
    )


class LLMSettings(BaseSettings):
    """What an LLM provider needs. The eval runner reads only this group."""

    model_config = _CONFIG

    # openai_compatible: Ollama and similar servers. openai: the OpenAI API.
    llm_provider: Literal["openai_compatible", "openai"] = "openai_compatible"
    llm_base_url: str = Field(min_length=1)
    llm_model: str = Field(min_length=1)
    llm_api_key: SecretStr | None = None  # local Ollama needs no key
    # Qwen 3.5 thinks at length by default and can spend its whole output budget on it;
    # "none" turns that off. Leave unset for models that do not accept the parameter.
    llm_reasoning_effort: str | None = None
    # "default" sends no temperature, for models that accept only their own default.
    llm_temperature: Annotated[float | None, BeforeValidator(_default_means_none)] = Field(
        default=0.0, ge=0, le=2
    )
    llm_max_output_tokens: int = Field(default=4096, gt=0)
    llm_timeout_seconds: float = Field(default=180.0, gt=0)

    _strip_llm_url = field_validator("llm_base_url")(_strip_trailing_slash)


class Settings(DatabaseSettings, StorageSettings, LLMSettings):
    """All deploy-specific config. Nothing here has a hardcoded host."""

    model_config = _CONFIG

    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"

    # Addresses (or networks, e.g. 172.16.0.0/12) of the reverse proxy in front of the
    # app. Only requests from these may set the client address with X-Forwarded-For;
    # the sign-in limit counts by that address. Never "*" while the app's own port is
    # reachable without the proxy: anyone could then choose their address.
    forwarded_allow_ips: str = "127.0.0.1"

    # Max time for each /ready probe (DB, storage, LLM), in seconds.
    readiness_timeout_seconds: float = Field(default=2.0, gt=0, le=30)

    # Upload guards. Bigger or longer PDFs are refused before they reach storage.
    max_upload_bytes: int = Field(default=5 * 1024 * 1024, gt=0)
    max_upload_pages: int = Field(default=10, gt=0)

    # How long a download link works, and the most documents one export may hold.
    download_url_seconds: int = Field(default=300, gt=0, le=3600)
    export_max_documents: int = Field(default=10_000, gt=0)

    # Queue: a job that keeps failing with errors worth a retry goes to `dead` after this.
    job_max_attempts: int = Field(default=5, gt=0)
    # How long a claimed job stays locked to one worker. Another worker may take it over
    # after that, so it must be longer than one job: two LLM calls (the answer and its retry).
    job_visibility_seconds: float = Field(default=600.0, gt=0)
    # Retry delay: base * 2^(attempt - 1), at most the max, with jitter (50-100% of it).
    job_retry_base_seconds: float = Field(default=10.0, ge=0)
    job_retry_max_seconds: float = Field(default=600.0, ge=0)
    # How long an idle worker waits before it looks at the queue again.
    worker_poll_seconds: float = Field(default=1.0, gt=0)
    # Most the instance may spend on LLM calls per UTC day, in USD, over all tenants. At
    # the cap the worker stops taking jobs until the next UTC day. Unset: no cap (local
    # models). Needs a price for LLM_MODEL in llm/prices.toml, or the worker will not start.
    llm_daily_spend_cap_usd: Decimal | None = Field(default=None, ge=0)

    # Business checks: rounding tolerance for amounts, date limits, how far an invoice
    # may exceed its PO, and the near-duplicate window.
    check_amount_tolerance: Decimal = Field(default=_CHECKS.amount_tolerance, ge=0)
    check_max_invoice_age_days: int = Field(default=_CHECKS.max_invoice_age_days, gt=0)
    check_max_payment_term_days: int = Field(default=_CHECKS.max_payment_term_days, gt=0)
    po_quantity_tolerance_percent: Decimal = Field(
        default=_CHECKS.po_quantity_tolerance_percent, ge=0
    )
    po_price_tolerance_percent: Decimal = Field(default=_CHECKS.po_price_tolerance_percent, ge=0)
    duplicate_window_days: int = Field(default=_CHECKS.duplicate_window_days, ge=0)

    # Web sign-in. The cookie is Secure (HTTPS only) unless this is turned off for
    # plain-HTTP local dev; a sign-in lasts this many hours.
    session_cookie_secure: bool = True
    session_max_age_hours: int = Field(default=12, gt=0, le=24 * 30)
    # Sign-in is refused after this many failures per email or per client IP in the window.
    login_max_failures_per_email: int = Field(default=5, gt=0)
    login_max_failures_per_ip: int = Field(default=20, gt=0)
    login_window_minutes: int = Field(default=15, gt=0)

    # The demo seed: the synthetic dataset (PDFs, suppliers, purchase orders) and the
    # recorded answers of one eval run. The defaults work from a checkout of the repo;
    # the image sets both to its own copy.
    demo_dataset_dir: Path = Path("evals/dataset/v1")
    demo_run_file: Path = Path("evals/runs/v1-qwen3.5-9b.jsonl")

    # Visitor uploads: "Try it with your own PDF" opens a sandbox tenant of its own,
    # deleted after the retention time. Off unless turned on. Limits per sandbox, and
    # per client address per UTC day (files over all its sandboxes, and sandboxes).
    # Retention is at least a day, so today's sandboxes still exist to be counted.
    demo_uploads_enabled: bool = False
    sandbox_max_files: int = Field(default=3, gt=0)
    sandbox_max_files_per_ip_per_day: int = Field(default=10, gt=0)
    sandbox_max_per_ip_per_day: int = Field(default=3, gt=0)
    sandbox_retention_hours: int = Field(default=24, ge=24, le=24 * 7)

    def check_settings(self) -> CheckSettings:
        return CheckSettings(
            amount_tolerance=self.check_amount_tolerance,
            max_invoice_age_days=self.check_max_invoice_age_days,
            max_payment_term_days=self.check_max_payment_term_days,
            po_quantity_tolerance_percent=self.po_quantity_tolerance_percent,
            po_price_tolerance_percent=self.po_price_tolerance_percent,
            duplicate_window_days=self.duplicate_window_days,
        )

    @model_validator(mode="after")
    def _visibility_covers_one_job(self) -> Self:
        if self.job_visibility_seconds <= 2 * self.llm_timeout_seconds:
            raise ValueError(
                "JOB_VISIBILITY_SECONDS must be longer than two LLM calls "
                f"(2 x LLM_TIMEOUT_SECONDS = {2 * self.llm_timeout_seconds:g})"
            )
        return self


@lru_cache
def get_settings() -> Settings:
    """Settings for the running process, read once."""
    return Settings()  # pyright: ignore[reportCallIssue]  # values come from the environment
