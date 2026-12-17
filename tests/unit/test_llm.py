import json
from collections.abc import Callable
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import openai
import pytest

from invoiceflow.llm.base import (
    LLMAuthError,
    LLMEmptyResponseError,
    LLMError,
    LLMRateLimitError,
    LLMRequestError,
    LLMTimeoutError,
    LLMUnavailableError,
    Message,
    Usage,
)
from invoiceflow.llm.factory import create_provider
from invoiceflow.llm.fake import FakeProvider, reply
from invoiceflow.llm.openai_compatible import OpenAICompatibleProvider, ProviderKind
from invoiceflow.llm.prices import cost_usd, load_prices
from invoiceflow.settings import LLMSettings

pytestmark = pytest.mark.anyio

MESSAGES = [Message("system", "You extract data."), Message("user", "Invoice text")]
SCHEMA = {"type": "object", "properties": {"a": {"type": "string"}}, "required": ["a"]}

Handler = Callable[[httpx.Request], httpx.Response]


def completion(
    content: str | None = '{"a": "x"}',
    *,
    finish_reason: str = "stop",
    refusal: str | None = None,
    usage: dict[str, int] | None = None,
) -> dict[str, Any]:
    return {
        "id": "chatcmpl-1",
        "object": "chat.completion",
        "created": 0,
        "model": "served-model",
        "choices": [
            {
                "index": 0,
                "finish_reason": finish_reason,
                "message": {"role": "assistant", "content": content, "refusal": refusal},
            }
        ],
        "usage": usage
        if usage is not None
        else {"prompt_tokens": 120, "completion_tokens": 30, "total_tokens": 150},
    }


def provider_with(
    handler: Handler,
    *,
    kind: ProviderKind = "openai_compatible",
    temperature: float | None = 0.0,
    reasoning_effort: str | None = "none",
) -> OpenAICompatibleProvider:
    client = openai.AsyncOpenAI(
        base_url="http://llm.test/v1",
        api_key="test-key",
        max_retries=0,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    return OpenAICompatibleProvider(
        client,
        kind=kind,
        model="qwen3.5:4b",
        max_output_tokens=2048,
        temperature=temperature,
        reasoning_effort=reasoning_effort,
    )


def capture(response: httpx.Response) -> tuple[list[dict[str, Any]], Handler]:
    sent: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content))
        return response

    return sent, handler


# OpenAI-compatible provider --------------------------------------------------------------


async def test_request_for_an_openai_compatible_server() -> None:
    sent, handler = capture(httpx.Response(200, json=completion()))
    provider = provider_with(handler)

    await provider.complete(MESSAGES, json_schema=SCHEMA, schema_name="invoice")

    body = sent[0]
    assert body["model"] == "qwen3.5:4b"
    assert body["messages"] == [
        {"role": "system", "content": "You extract data."},
        {"role": "user", "content": "Invoice text"},
    ]
    assert body["max_tokens"] == 2048
    assert "max_completion_tokens" not in body
    assert body["temperature"] == 0.0
    assert body["reasoning_effort"] == "none"
    assert body["response_format"] == {
        "type": "json_schema",
        "json_schema": {"name": "invoice", "schema": SCHEMA, "strict": True},
    }


async def test_request_for_the_openai_api() -> None:
    sent, handler = capture(httpx.Response(200, json=completion()))
    provider = provider_with(handler, kind="openai", temperature=None, reasoning_effort=None)

    await provider.complete(MESSAGES)

    body = sent[0]
    assert body["max_completion_tokens"] == 2048
    assert "max_tokens" not in body
    assert "temperature" not in body
    assert "reasoning_effort" not in body
    assert "response_format" not in body


async def test_response_text_usage_and_latency() -> None:
    _, handler = capture(httpx.Response(200, json=completion('{"a": "x"}')))

    response = await provider_with(handler).complete(MESSAGES)

    assert response.text == '{"a": "x"}'
    assert response.model == "served-model"
    assert response.usage == Usage(input_tokens=120, output_tokens=30)
    assert response.latency_ms >= 0
    assert response.finish_reason == "stop"
    assert not response.truncated


async def test_truncated_answer_is_marked() -> None:
    _, handler = capture(httpx.Response(200, json=completion('{"a": "x', finish_reason="length")))

    response = await provider_with(handler).complete(MESSAGES)

    assert response.truncated


async def test_empty_content_is_an_empty_string() -> None:
    _, handler = capture(httpx.Response(200, json=completion(None)))

    response = await provider_with(handler).complete(MESSAGES)

    assert response.text == ""


async def test_refusal_is_an_error() -> None:
    _, handler = capture(httpx.Response(200, json=completion(None, refusal="I can't help")))

    with pytest.raises(LLMEmptyResponseError, match="refused"):
        await provider_with(handler).complete(MESSAGES)


@pytest.mark.parametrize(
    ("status", "error"),
    [
        (400, LLMRequestError),
        (401, LLMAuthError),
        (403, LLMAuthError),
        (404, LLMRequestError),
        (429, LLMRateLimitError),
        (500, LLMUnavailableError),
        (503, LLMUnavailableError),
    ],
)
async def test_http_errors_are_mapped(status: int, error: type[LLMError]) -> None:
    _, handler = capture(httpx.Response(status, json={"error": {"message": "secret detail"}}))

    with pytest.raises(error) as raised:
        await provider_with(handler).complete(MESSAGES)

    assert "secret detail" not in str(raised.value)


async def test_connection_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    with pytest.raises(LLMUnavailableError, match="cannot reach"):
        await provider_with(handler).complete(MESSAGES)


async def test_timeout() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow", request=request)

    with pytest.raises(LLMTimeoutError):
        await provider_with(handler).complete(MESSAGES)


async def test_aclose_closes_the_client() -> None:
    _, handler = capture(httpx.Response(200, json=completion()))
    provider = provider_with(handler)

    await provider.aclose()

    assert provider._client.is_closed()


# Factory and settings -------------------------------------------------------------------


def llm_settings(**overrides: Any) -> LLMSettings:
    values: dict[str, Any] = {
        "llm_base_url": "http://llm.test/v1/",
        "llm_model": "qwen3.5:4b",
        **overrides,
    }
    return LLMSettings(_env_file=None, **values)


def test_llm_settings_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("LLM_PROVIDER", "LLM_REASONING_EFFORT", "LLM_TEMPERATURE", "LLM_API_KEY"):
        monkeypatch.delenv(name, raising=False)

    settings = llm_settings()

    assert settings.llm_provider == "openai_compatible"
    assert settings.llm_base_url == "http://llm.test/v1"
    assert settings.llm_api_key is None
    assert settings.llm_reasoning_effort is None
    assert settings.llm_temperature == 0.0
    assert settings.llm_max_output_tokens == 4096


@pytest.mark.parametrize(
    ("value", "expected"), [("default", None), ("DEFAULT", None), ("0.2", 0.2)]
)
def test_temperature_default_sends_none(value: str, expected: float | None) -> None:
    assert llm_settings(llm_temperature=value).llm_temperature == expected


def test_empty_temperature_keeps_zero(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LLM_TEMPERATURE", "")

    assert llm_settings().llm_temperature == 0.0


async def test_factory_builds_the_configured_provider() -> None:
    provider = create_provider(
        llm_settings(llm_provider="openai", llm_api_key="sk-test", llm_temperature=None)
    )

    assert isinstance(provider, OpenAICompatibleProvider)
    assert provider.model == "qwen3.5:4b"
    body = provider.request_body(MESSAGES, None, "output")
    assert "max_completion_tokens" in body
    assert "temperature" not in body
    assert provider._client.max_retries == 0
    await provider.aclose()


# Fake provider --------------------------------------------------------------------------


async def test_fake_provider_replays_and_records() -> None:
    fake = FakeProvider([reply("first"), LLMTimeoutError("slow"), reply("third")])

    assert (await fake.complete(MESSAGES, json_schema=SCHEMA)).text == "first"
    with pytest.raises(LLMTimeoutError):
        await fake.complete(MESSAGES)
    assert (await fake.complete(MESSAGES)).text == "third"
    assert len(fake.calls) == 3
    assert fake.calls[0].json_schema == SCHEMA
    assert fake.calls[0].messages == MESSAGES


async def test_fake_provider_without_replies_fails_loudly() -> None:
    with pytest.raises(AssertionError, match="no reply left"):
        await FakeProvider([]).complete(MESSAGES)


async def test_fake_provider_from_recording(tmp_path: Path) -> None:
    path = tmp_path / "recording.json"
    path.write_text(
        json.dumps(
            {
                "model": "qwen3.5:4b",
                "replies": [{"text": "{}", "input_tokens": 900, "output_tokens": 200}],
            }
        )
    )

    response = await FakeProvider.from_recording(path).complete(MESSAGES)

    assert response.model == "qwen3.5:4b"
    assert response.usage == Usage(900, 200)


# Prices ---------------------------------------------------------------------------------


def test_cost_from_the_price_table(tmp_path: Path) -> None:
    path = tmp_path / "prices.toml"
    path.write_text(
        '[models."hosted-small"]\n'
        "input_per_million = 0.40\noutput_per_million = 1.60\n"
        'checked = "2026-12-16"\nsource = "test"\n'
    )
    prices = load_prices(path)

    cost = cost_usd("hosted-small", Usage(input_tokens=1500, output_tokens=500), prices)

    assert cost == Decimal("0.0014")  # 1500 * 0.40 / 1e6 + 500 * 1.60 / 1e6


def test_unknown_model_has_no_cost() -> None:
    assert cost_usd("unknown-model", Usage(1000, 1000), load_prices()) is None


def test_local_models_cost_zero() -> None:
    prices = load_prices()

    for model in ("qwen3.5:4b", "qwen3.5:9b"):
        assert prices[model].local
        assert cost_usd(model, Usage(5000, 2000), prices) == 0
