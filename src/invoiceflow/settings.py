"""Application settings, read from environment variables (and `.env` in dev).

Small groups (`DatabaseSettings`, `StorageSettings`) let one-off commands such as
migrations and bucket setup run with only the variables they need.
"""

from functools import lru_cache
from typing import Literal

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# env_ignore_empty: `LLM_API_KEY=` in .env means "not set", not an empty secret.
_CONFIG = SettingsConfigDict(env_file=".env", extra="ignore", env_ignore_empty=True)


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

    _strip_endpoint = field_validator("s3_endpoint_url")(_strip_trailing_slash)


class Settings(DatabaseSettings, StorageSettings):
    """All deploy-specific config. Nothing here has a hardcoded host."""

    model_config = _CONFIG

    # LLM. Only the OpenAI-compatible provider exists in M0; others arrive in M2.
    llm_provider: Literal["openai_compatible"] = "openai_compatible"
    llm_base_url: str = Field(min_length=1)
    llm_model: str = Field(min_length=1)
    llm_api_key: SecretStr | None = None  # local Ollama needs no key

    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"

    # Max time for each /ready probe (DB, storage, LLM), in seconds.
    readiness_timeout_seconds: float = Field(default=2.0, gt=0, le=30)

    _strip_llm_url = field_validator("llm_base_url")(_strip_trailing_slash)


@lru_cache
def get_settings() -> Settings:
    """Settings for the running process, read once."""
    return Settings()  # pyright: ignore[reportCallIssue]  # values come from the environment
