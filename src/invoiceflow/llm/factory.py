"""Build the configured provider from settings."""

import openai

from invoiceflow.llm.base import Provider
from invoiceflow.llm.openai_compatible import OpenAICompatibleProvider
from invoiceflow.settings import LLMSettings

# Ollama ignores the key, but the SDK requires one.
_NO_KEY = "not-needed"


def create_provider(settings: LLMSettings) -> Provider:
    key = settings.llm_api_key.get_secret_value() if settings.llm_api_key else _NO_KEY
    client = openai.AsyncOpenAI(
        base_url=settings.llm_base_url,
        api_key=key,
        timeout=settings.llm_timeout_seconds,
        max_retries=0,  # retries are the caller's decision
    )
    return OpenAICompatibleProvider(
        client,
        kind=settings.llm_provider,
        model=settings.llm_model,
        max_output_tokens=settings.llm_max_output_tokens,
        temperature=settings.llm_temperature,
        reasoning_effort=settings.llm_reasoning_effort,
    )
