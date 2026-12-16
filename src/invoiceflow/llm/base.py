"""The provider interface: messages in, text and usage out."""

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Literal, Protocol

Role = Literal["system", "user", "assistant"]
JsonSchema = dict[str, Any]


@dataclass(frozen=True)
class Message:
    role: Role
    content: str


@dataclass(frozen=True)
class Usage:
    input_tokens: int
    output_tokens: int

    def __add__(self, other: "Usage") -> "Usage":
        return Usage(
            self.input_tokens + other.input_tokens, self.output_tokens + other.output_tokens
        )


@dataclass(frozen=True)
class LLMResponse:
    text: str
    model: str  # as the server reports it
    usage: Usage
    latency_ms: float
    finish_reason: str | None

    @property
    def truncated(self) -> bool:
        """The answer stopped at the output token limit."""
        return self.finish_reason == "length"


class LLMError(Exception):
    """A call failed. The message is safe to log: it never holds the prompt or the key."""


class LLMUnavailableError(LLMError):
    """The server cannot be reached or had an internal error."""


class LLMTimeoutError(LLMError):
    pass


class LLMRateLimitError(LLMError):
    pass


class LLMAuthError(LLMError):
    """Missing or wrong API key, or no access to the model."""


class LLMRequestError(LLMError):
    """The server rejected the request, for example an unknown model."""


class LLMEmptyResponseError(LLMError):
    """The server answered without any text, or refused."""


class Provider(Protocol):
    """One configured model on one server."""

    @property
    def model(self) -> str: ...

    async def complete(
        self,
        messages: Sequence[Message],
        *,
        json_schema: JsonSchema | None = None,
        schema_name: str = "output",
    ) -> LLMResponse:
        """One call. With `json_schema`, the server is asked for JSON in that shape.

        The answer is never trusted to match the schema: callers validate it.
        """
        ...

    async def aclose(self) -> None: ...
