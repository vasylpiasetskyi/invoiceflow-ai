"""Extract an `Invoice` from PDF text with an LLM: ask, validate, retry once, then give up.

Validation failures are results, not exceptions: the caller gets `invoice=None` and
the reason. Provider errors (server down, timeout, quota) are raised, because the
caller decides whether to retry later.

Each call that returns an answer is reported to `on_call` as soon as it returns, before
the answer is checked, so a caller can count spend that a later failure would lose.
"""

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from decimal import Decimal

from invoiceflow.extraction.answer import ANSWER_SCHEMA, AnswerError, parse_answer
from invoiceflow.extraction.schema import Invoice
from invoiceflow.llm.base import LLMError, LLMResponse, Message, Provider, Usage
from invoiceflow.llm.budget import CallRecord
from invoiceflow.llm.prices import Price, cost_usd
from invoiceflow.prompts import Prompt

logger = logging.getLogger(__name__)

MAX_ATTEMPTS = 2  # the first answer, and one retry with the validation errors

OnCall = Callable[[CallRecord], Awaitable[None]]


@dataclass(frozen=True)
class ExtractionResult:
    invoice: Invoice | None
    model: str
    prompt_id: str
    attempts: int
    usage: Usage
    latency_ms: float
    cost_usd: Decimal | None  # None when the model has no price
    error: str | None = None  # why `invoice` is None
    problems: list[str] = field(default_factory=list)  # from the last failed attempt

    @property
    def ok(self) -> bool:
        return self.invoice is not None


def build_messages(prompt: Prompt, pdf_text: str) -> list[Message]:
    return [Message("system", prompt.text), Message("user", f"Invoice text:\n\n{pdf_text}")]


def retry_message(problems: list[str]) -> Message:
    listed = "\n".join(f"- {problem}" for problem in problems)
    return Message(
        "user",
        "Your answer cannot be used:\n"
        f"{listed}\n"
        "Return the complete corrected JSON object, following the same rules.",
    )


async def extract_invoice(
    pdf_text: str,
    provider: Provider,
    prompt: Prompt,
    prices: dict[str, Price],
    *,
    on_call: OnCall | None = None,
) -> ExtractionResult:
    messages = build_messages(prompt, pdf_text)
    usage = Usage(0, 0)
    latency_ms = 0.0
    cost: Decimal | None = Decimal(0)
    problems: list[str] = []

    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            response = await provider.complete(
                messages, json_schema=ANSWER_SCHEMA, schema_name="invoice"
            )
        except LLMError as error:
            _log_call(provider.model, prompt, attempt, None, None, type(error).__name__)
            raise

        call_cost = cost_usd(provider.model, response.usage, prices)
        usage += response.usage
        latency_ms += response.latency_ms
        cost = None if cost is None or call_cost is None else cost + call_cost

        invoice: Invoice | None = None
        if response.truncated:
            # A retry would hit the same output limit; stop with the cause.
            outcome = "truncated"
        else:
            try:
                invoice = parse_answer(response.text)
                outcome = "ok"
            except AnswerError as error:
                problems = error.problems
                outcome = "invalid"

        _log_call(provider.model, prompt, attempt, response, call_cost, outcome)
        if on_call is not None:
            await on_call(
                CallRecord(
                    model=provider.model,
                    prompt_id=prompt.id,
                    attempt=attempt,
                    outcome=outcome,
                    usage=response.usage,
                    cost_usd=call_cost,
                    latency_ms=response.latency_ms,
                )
            )

        if outcome == "truncated":
            return _failed(provider, prompt, attempt, usage, latency_ms, cost, "truncated", [])
        if invoice is None:
            messages = [*messages, Message("assistant", response.text), retry_message(problems)]
            continue
        return ExtractionResult(
            invoice=invoice,
            model=provider.model,
            prompt_id=prompt.id,
            attempts=attempt,
            usage=usage,
            latency_ms=latency_ms,
            cost_usd=cost,
        )

    return _failed(provider, prompt, MAX_ATTEMPTS, usage, latency_ms, cost, "invalid", problems)


def _failed(
    provider: Provider,
    prompt: Prompt,
    attempts: int,
    usage: Usage,
    latency_ms: float,
    cost: Decimal | None,
    error: str,
    problems: list[str],
) -> ExtractionResult:
    return ExtractionResult(
        invoice=None,
        model=provider.model,
        prompt_id=prompt.id,
        attempts=attempts,
        usage=usage,
        latency_ms=latency_ms,
        cost_usd=cost,
        error=error,
        problems=problems,
    )


def _log_call(
    model: str,
    prompt: Prompt,
    attempt: int,
    response: LLMResponse | None,
    cost: Decimal | None,
    outcome: str,
) -> None:
    """One line per LLM call. Never the invoice text or the answer."""
    logger.info(
        "llm call",
        extra={
            "fields": {
                "model": model,
                "prompt": prompt.id,
                "attempt": attempt,
                "outcome": outcome,
                "input_tokens": response.usage.input_tokens if response else None,
                "output_tokens": response.usage.output_tokens if response else None,
                "latency_ms": round(response.latency_ms) if response else None,
                "cost_usd": str(cost) if cost is not None else None,
            }
        },
    )
