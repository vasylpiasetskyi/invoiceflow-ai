"""Provider for any server that speaks the OpenAI chat completions API.

Two kinds, because servers differ in one parameter:
- `openai_compatible` (Ollama, vLLM and similar) limits output with `max_tokens`;
  Ollama ignores `max_completion_tokens`.
- `openai` (the OpenAI API) uses `max_completion_tokens`; newer models reject
  `max_tokens`.

The SDK's own retries are off: a retry policy belongs to the caller, where it is
visible and counted.
"""

import time
from collections.abc import Sequence
from typing import Any, Literal

import openai

from invoiceflow.llm.base import (
    JsonSchema,
    LLMAuthError,
    LLMEmptyResponseError,
    LLMError,
    LLMRateLimitError,
    LLMRequestError,
    LLMResponse,
    LLMTimeoutError,
    LLMUnavailableError,
    Message,
    Usage,
)

ProviderKind = Literal["openai_compatible", "openai"]


class OpenAICompatibleProvider:
    def __init__(
        self,
        client: openai.AsyncOpenAI,
        *,
        kind: ProviderKind,
        model: str,
        max_output_tokens: int,
        temperature: float | None = 0.0,
        reasoning_effort: str | None = None,
    ) -> None:
        self._client = client
        self._kind = kind
        self._model = model
        self._max_output_tokens = max_output_tokens
        self._temperature = temperature
        self._reasoning_effort = reasoning_effort

    @property
    def model(self) -> str:
        return self._model

    def request_body(
        self, messages: Sequence[Message], json_schema: JsonSchema | None, schema_name: str
    ) -> dict[str, Any]:
        """The chat completions request, without the client's transport details."""
        limit = "max_tokens" if self._kind == "openai_compatible" else "max_completion_tokens"
        body: dict[str, Any] = {
            "model": self._model,
            "messages": [{"role": m.role, "content": m.content} for m in messages],
            limit: self._max_output_tokens,
        }
        if self._temperature is not None:
            body["temperature"] = self._temperature
        if self._reasoning_effort is not None:
            body["reasoning_effort"] = self._reasoning_effort
        if json_schema is not None:
            body["response_format"] = {
                "type": "json_schema",
                "json_schema": {"name": schema_name, "schema": json_schema, "strict": True},
            }
        return body

    async def complete(
        self,
        messages: Sequence[Message],
        *,
        json_schema: JsonSchema | None = None,
        schema_name: str = "output",
    ) -> LLMResponse:
        body = self.request_body(messages, json_schema, schema_name)
        started = time.perf_counter()
        try:
            completion = await self._client.chat.completions.create(**body)
        except openai.APIError as error:
            raise _map_error(error) from error
        latency_ms = (time.perf_counter() - started) * 1000

        if not completion.choices:
            raise LLMEmptyResponseError("response has no choices")
        choice = completion.choices[0]
        if choice.message.refusal:
            raise LLMEmptyResponseError("model refused to answer")
        usage = completion.usage
        return LLMResponse(
            text=choice.message.content or "",
            model=completion.model,
            usage=Usage(
                input_tokens=usage.prompt_tokens if usage else 0,
                output_tokens=usage.completion_tokens if usage else 0,
            ),
            latency_ms=latency_ms,
            finish_reason=choice.finish_reason,
        )

    async def aclose(self) -> None:
        await self._client.close()


def _map_error(error: openai.APIError) -> LLMError:
    """Turn SDK errors into ours. Messages name the problem, never the request."""
    if isinstance(error, openai.APITimeoutError):
        return LLMTimeoutError("LLM call timed out")
    if isinstance(error, openai.APIConnectionError):
        return LLMUnavailableError("cannot reach LLM endpoint")
    if isinstance(error, openai.RateLimitError):
        return LLMRateLimitError("LLM rate limit or quota reached")
    if isinstance(error, openai.AuthenticationError | openai.PermissionDeniedError):
        return LLMAuthError("LLM endpoint rejected the API key")
    if isinstance(error, openai.InternalServerError):
        return LLMUnavailableError(f"LLM endpoint error (HTTP {error.status_code})")
    if isinstance(error, openai.APIStatusError):
        return LLMRequestError(f"LLM endpoint rejected the request (HTTP {error.status_code})")
    return LLMError(f"LLM call failed ({type(error).__name__})")
