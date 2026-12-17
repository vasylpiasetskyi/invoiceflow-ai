"""A provider for tests: replays prepared responses and records what it was asked."""

import json
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path

from invoiceflow.llm.base import JsonSchema, LLMError, LLMResponse, Message, Usage


@dataclass(frozen=True)
class FakeCall:
    messages: list[Message]
    json_schema: JsonSchema | None


class FakeProvider:
    def __init__(self, replies: Iterable[LLMResponse | LLMError], model: str = "fake-model"):
        self._replies = list(replies)
        self._model = model
        self.calls: list[FakeCall] = []
        self.closed = False

    @classmethod
    def from_texts(cls, texts: Iterable[str], model: str = "fake-model") -> "FakeProvider":
        return cls((reply(text, model=model) for text in texts), model=model)

    @classmethod
    def from_recording(cls, path: Path) -> "FakeProvider":
        """Replies recorded from a real server: `{"model": ..., "replies": [...]}`."""
        data = json.loads(path.read_text())
        return cls(
            (
                reply(
                    item["text"],
                    model=data["model"],
                    input_tokens=item["input_tokens"],
                    output_tokens=item["output_tokens"],
                    finish_reason=item.get("finish_reason", "stop"),
                )
                for item in data["replies"]
            ),
            model=data["model"],
        )

    @property
    def model(self) -> str:
        return self._model

    async def complete(
        self,
        messages: Sequence[Message],
        *,
        json_schema: JsonSchema | None = None,
        schema_name: str = "output",
    ) -> LLMResponse:
        self.calls.append(FakeCall(list(messages), json_schema))
        if not self._replies:
            raise AssertionError("FakeProvider has no reply left for this call")
        next_reply = self._replies.pop(0)
        if isinstance(next_reply, LLMError):
            raise next_reply
        return next_reply

    async def aclose(self) -> None:
        self.closed = True


def reply(
    text: str,
    *,
    model: str = "fake-model",
    input_tokens: int = 100,
    output_tokens: int = 50,
    latency_ms: float = 10.0,
    finish_reason: str | None = "stop",
) -> LLMResponse:
    return LLMResponse(
        text=text,
        model=model,
        usage=Usage(input_tokens, output_tokens),
        latency_ms=latency_ms,
        finish_reason=finish_reason,
    )
