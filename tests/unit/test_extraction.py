import json
import logging
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from evals.dataset.build import DATASETS
from evals.dataset.models import DocumentTruth
from invoiceflow.extraction.answer import ANSWER_SCHEMA, Answer, AnswerError, parse_answer
from invoiceflow.extraction.extractor import MAX_ATTEMPTS, extract_invoice
from invoiceflow.llm.base import LLMTimeoutError, Usage
from invoiceflow.llm.fake import FakeProvider, reply
from invoiceflow.llm.prices import Price, load_prices
from invoiceflow.prompts import load_prompt

FIXTURES = Path(__file__).parent.parent / "fixtures" / "llm"
PROMPT = load_prompt("extraction", "v1")
PRICES = {
    "fake-model": Price(Decimal("1.00"), Decimal("2.00"), False, "2026-12-16", "test"),
}


def answer(**changes: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "supplier_name": "Corrisand Cleaning GmbH",
        "supplier_vat_id": "DE218401107",
        "invoice_number": "1612",
        "invoice_date": "2026-05-24",
        "due_date": "2026-06-07",
        "currency": "EUR",
        "po_number": "PO-2026-07042",
        "subtotal_amount": 199.86,
        "tax_amount": 13.99,
        "total_amount": 213.85,
        "line_items": [
            {
                "description": "Carpet deep clean per room, large",
                "quantity": 2,
                "unit_price": 99.93,
                "amount": 199.86,
            }
        ],
    }
    data.update(changes)
    return data


def text(**changes: Any) -> str:
    return json.dumps(answer(**changes))


# Prompt and schema ----------------------------------------------------------------------


def test_prompt_v1_loads_with_its_id() -> None:
    assert PROMPT.id == "extraction-v1"
    assert "tax_amount" in PROMPT.text


def test_schema_matches_the_answer_model() -> None:
    assert set(ANSWER_SCHEMA["properties"]) == set(Answer.model_fields)
    assert set(ANSWER_SCHEMA["required"]) == set(Answer.model_fields)
    assert ANSWER_SCHEMA["additionalProperties"] is False


def test_prompt_names_every_schema_field() -> None:
    for name in ANSWER_SCHEMA["properties"]:
        assert f"{name}:" in PROMPT.text, name


# Parsing the answer ---------------------------------------------------------------------


def test_valid_answer_becomes_an_invoice() -> None:
    invoice = parse_answer(text())

    assert invoice.supplier_tax_id == "DE218401107"
    assert invoice.invoice_date == date(2026, 5, 24)
    assert invoice.tax == Decimal("13.99")
    assert invoice.line_items[0].amount == Decimal("199.86")


def test_numbers_keep_every_digit() -> None:
    raw = text().replace('"total_amount": 213.85', '"total_amount": 123456789.123456789')

    assert parse_answer(raw).total == Decimal("123456789.123456789")


def test_answer_in_a_code_fence() -> None:
    assert parse_answer(f"```json\n{text()}\n```").invoice_number == "1612"


def test_null_fields_stay_empty() -> None:
    invoice = parse_answer(text(invoice_date=None, po_number=None, tax_amount=None))

    assert invoice.invoice_date is None
    assert invoice.po_number is None
    assert invoice.tax is None


@pytest.mark.parametrize(
    ("changes", "expected"),
    [
        ({"invoice_date": "24.05.2026"}, {"invoice_date": date(2026, 5, 24)}),
        ({"invoice_date": "May 24, 2026"}, {"invoice_date": date(2026, 5, 24)}),
        ({"total_amount": "1.234,56"}, {"total": Decimal("1234.56")}),
        ({"currency": "€"}, {"currency": "EUR"}),
        ({"currency": "eur"}, {"currency": "EUR"}),
        ({"supplier_name": "  Corrisand  "}, {"supplier_name": "Corrisand"}),
        ({"po_number": ""}, {"po_number": None}),
    ],
)
def test_values_are_normalized(changes: dict[str, Any], expected: dict[str, Any]) -> None:
    invoice = parse_answer(text(**changes))

    for name, value in expected.items():
        assert getattr(invoice, name) == value


@pytest.mark.parametrize(
    ("raw", "problem"),
    [
        ("", "the answer is empty"),
        ("Sure! Here is the invoice.", "not valid JSON"),
        ("[1, 2]", "one JSON object"),
        (text(tax_amount="VAT"), "tax_amount: expected a number, got 'VAT'"),
        (text(invoice_date="next Tuesday"), "invoice_date: expected a date"),
        (text(invoice_date="03/04/2026"), "invoice_date: expected a date"),  # ambiguous
        (text(currency="$"), "currency: expected a three-letter currency code"),
        (text(total_amount=True), "total_amount: expected a number"),
        (text(tax="12.00"), "tax: unknown field, remove it"),
    ],
)
def test_bad_answers_say_what_is_wrong(raw: str, problem: str) -> None:
    with pytest.raises(AnswerError) as error:
        parse_answer(raw)

    assert any(problem in item for item in error.value.problems), error.value.problems


def test_missing_field_asks_for_null() -> None:
    data = answer()
    del data["due_date"]

    with pytest.raises(AnswerError) as error:
        parse_answer(json.dumps(data))

    assert error.value.problems == [
        "due_date: field is missing (use null if it is not on the invoice)"
    ]


def test_problem_inside_a_line_item_names_the_row() -> None:
    rows = [answer()["line_items"][0], {**answer()["line_items"][0], "amount": "n/a"}]

    with pytest.raises(AnswerError) as error:
        parse_answer(text(line_items=rows))

    assert error.value.problems == ["line_items.1.amount: expected a number, got 'n/a'"]


# The extractor --------------------------------------------------------------------------


@pytest.mark.anyio
async def test_first_answer_valid() -> None:
    provider = FakeProvider([reply(text(), input_tokens=1000, output_tokens=500)])

    result = await extract_invoice("invoice text", provider, PROMPT, PRICES)

    assert result.ok
    assert result.attempts == 1
    assert result.prompt_id == "extraction-v1"
    assert result.usage == Usage(1000, 500)
    assert result.cost_usd == Decimal("0.002")  # 1000 * 1.00 / 1e6 + 500 * 2.00 / 1e6
    call = provider.calls[0]
    assert call.json_schema == ANSWER_SCHEMA
    assert call.messages[0].content == PROMPT.text
    assert "invoice text" in call.messages[1].content


@pytest.mark.anyio
async def test_retry_sends_the_problems_and_the_previous_answer() -> None:
    bad = text(tax_amount="VAT")
    provider = FakeProvider([reply(bad), reply(text())])

    result = await extract_invoice("invoice text", provider, PROMPT, PRICES)

    assert result.ok
    assert result.attempts == 2
    assert result.usage == Usage(200, 100)  # both calls counted
    retry = provider.calls[1].messages
    assert retry[-2].role == "assistant"
    assert retry[-2].content == bad
    assert "tax_amount: expected a number, got 'VAT'" in retry[-1].content


@pytest.mark.anyio
async def test_two_bad_answers_give_a_failed_result() -> None:
    provider = FakeProvider([reply("not json"), reply(text(tax_amount="VAT"))])

    result = await extract_invoice("invoice text", provider, PROMPT, PRICES)

    assert not result.ok
    assert result.invoice is None
    assert result.attempts == MAX_ATTEMPTS
    assert result.error == "invalid"
    assert result.problems == ["tax_amount: expected a number, got 'VAT'"]
    assert result.cost_usd == Decimal("0.0004")  # failed calls still cost money


@pytest.mark.anyio
async def test_truncated_answer_is_not_retried() -> None:
    provider = FakeProvider([reply('{"supplier_name": "Corr', finish_reason="length")])

    result = await extract_invoice("invoice text", provider, PROMPT, PRICES)

    assert result.error == "truncated"
    assert result.attempts == 1
    assert len(provider.calls) == 1


@pytest.mark.anyio
async def test_provider_errors_are_raised() -> None:
    provider = FakeProvider([LLMTimeoutError("slow")])

    with pytest.raises(LLMTimeoutError):
        await extract_invoice("invoice text", provider, PROMPT, PRICES)


@pytest.mark.anyio
async def test_unknown_price_gives_no_cost() -> None:
    provider = FakeProvider([reply(text())], model="unpriced-model")

    result = await extract_invoice("invoice text", provider, PROMPT, PRICES)

    assert result.ok
    assert result.cost_usd is None


@pytest.mark.anyio
async def test_one_log_line_per_call_without_document_content(
    caplog: pytest.LogCaptureFixture,
) -> None:
    provider = FakeProvider([reply(text(tax_amount="VAT")), reply(text())])

    with caplog.at_level(logging.INFO, logger="invoiceflow.extraction.extractor"):
        await extract_invoice("SECRET INVOICE TEXT", provider, PROMPT, PRICES)

    records = [r for r in caplog.records if r.getMessage() == "llm call"]
    assert [r.fields["outcome"] for r in records] == ["invalid", "ok"]  # type: ignore[attr-defined]
    assert records[0].fields["prompt"] == "extraction-v1"  # type: ignore[attr-defined]
    logged = caplog.text + "".join(str(r.__dict__) for r in records)
    assert "SECRET INVOICE TEXT" not in logged
    assert "Corrisand" not in logged


@pytest.mark.anyio
async def test_recorded_qwen_answer_matches_the_truth() -> None:
    provider = FakeProvider.from_recording(FIXTURES / "qwen3.5-4b-inv-0002.json")
    truth = DocumentTruth.model_validate_json(
        (DATASETS / "v1" / "documents" / "inv-0002.json").read_text()
    )

    result = await extract_invoice("recorded", provider, PROMPT, load_prices())

    assert result.ok
    assert result.invoice == truth.invoice
    assert result.cost_usd == 0  # local model
