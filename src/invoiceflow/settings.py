"""Application settings, read from environment variables (and `.env` in dev)."""

from functools import lru_cache
from typing import Literal

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class DatabaseSettings(BaseSettings):
    """Only what migrations need, so `alembic upgrade` does not require S3 or LLM config."""

    # env_ignore_empty: `LLM_API_KEY=` in .env means "not set", not an empty secret.
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", env_ignore_empty=True)

    # The URL holds a password, so it is a secret.
    database_url: SecretStr


class Settings(DatabaseSettings):
    """All deploy-specific config. Nothing here has a hardcoded host."""

    # S3-compatible storage. No endpoint means the provider's default (e.g. AWS S3).
    s3_endpoint_url: str | None = None
    s3_bucket: str = Field(min_length=1)
    s3_access_key: SecretStr
    s3_secret_key: SecretStr
    s3_region: str = "us-east-1"

    # LLM. Only the OpenAI-compatible provider exists in M0; others arrive in M2.
    llm_provider: Literal["openai_compatible"] = "openai_compatible"
    llm_base_url: str = Field(min_length=1)
    llm_model: str = Field(min_length=1)
    llm_api_key: SecretStr | None = None  # local Ollama needs no key

    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"

    # Max time for each /ready probe (DB, storage, LLM), in seconds.
    readiness_timeout_seconds: float = Field(default=2.0, gt=0, le=30)

    @field_validator("llm_base_url", "s3_endpoint_url")
    @classmethod
    def _strip_trailing_slash(cls, value: str | None) -> str | None:
        return value.rstrip("/") if value else value


@lru_cache
def get_settings() -> Settings:
    """Settings for the running process, read once."""
    return Settings()  # pyright: ignore[reportCallIssue]  # values come from the environment
