"""The model's answer: its JSON schema, and its conversion to an `Invoice`.

The output names are chosen to leave no room for guessing (`tax_amount`, not `tax`).
Every field is required and may be null, which is also what strict structured output
on hosted APIs demands. Amounts are JSON numbers, so a server that enforces the schema
cannot produce a word where an amount belongs; the JSON is parsed straight into
`Decimal`, so no float rounding creeps in.
"""

import json
import re
from datetime import date
from decimal import Decimal
from typing import Annotated, Any

from pydantic import BaseModel, BeforeValidator, ConfigDict, ValidationError

from invoiceflow.extraction.normalize import parse_amount, parse_date
from invoiceflow.extraction.schema import Invoice, LineItem
from invoiceflow.llm.base import JsonSchema

_NUMBER = {"type": ["number", "null"]}
_TEXT = {"type": ["string", "null"]}

_LINE_ITEM_SCHEMA: JsonSchema = {
    "type": "object",
    "properties": {
        "description": {"type": "string"},
        "quantity": _NUMBER,
        "unit_price": _NUMBER,
        "amount": _NUMBER,
    },
    "required": ["description", "quantity", "unit_price", "amount"],
    "additionalProperties": False,
}

ANSWER_SCHEMA: JsonSchema = {
    "type": "object",
    "properties": {
        "supplier_name": _TEXT,
        "supplier_vat_id": _TEXT,
        "invoice_number": _TEXT,
        "invoice_date": _TEXT,
        "due_date": _TEXT,
        "currency": _TEXT,
        "po_number": _TEXT,
        "subtotal_amount": _NUMBER,
        "tax_amount": _NUMBER,
        "total_amount": _NUMBER,
        "line_items": {"type": "array", "items": _LINE_ITEM_SCHEMA},
    },
    "required": [
        "supplier_name",
        "supplier_vat_id",
        "invoice_number",
        "invoice_date",
        "due_date",
        "currency",
        "po_number",
        "subtotal_amount",
        "tax_amount",
        "total_amount",
        "line_items",
    ],
    "additionalProperties": False,
}

_CODE_FENCE = re.compile(r"^```(?:json)?\s*(.*?)\s*```$", re.DOTALL)
_CURRENCY_SYMBOLS = {"€": "EUR", "£": "GBP"}  # "$" is ambiguous: USD, CAD, AUD, ...


def _amount(value: object) -> object:
    if isinstance(value, bool):
        raise ValueError("expected a number")
    if isinstance(value, str):
        parsed = parse_amount(value)
        if parsed is None:
            raise ValueError(f"expected a number, got {value!r}")
        return parsed
    if isinstance(value, int | float):
        return Decimal(str(value))
    return value


def _date(value: object) -> object:
    if not isinstance(value, str) or not value.strip():
        return value or None
    try:
        return date.fromisoformat(value.strip())
    except ValueError:
        parsed = parse_date(value)
        if parsed is None:
            raise ValueError(f"expected a date as YYYY-MM-DD, got {value!r}") from None
        return parsed


def _currency(value: object) -> object:
    if not isinstance(value, str) or not value.strip():
        return value or None
    code = _CURRENCY_SYMBOLS.get(value.strip(), value.strip().upper())
    if not re.fullmatch(r"[A-Z]{3}", code):
        raise ValueError(f"expected a three-letter currency code, got {value!r}")
    return code


Amount = Annotated[Decimal | None, BeforeValidator(_amount)]
DateValue = Annotated[date | None, BeforeValidator(_date)]
_CONFIG = ConfigDict(extra="forbid", str_strip_whitespace=True)


class AnswerLineItem(BaseModel):
    model_config = _CONFIG

    description: str
    quantity: Amount
    unit_price: Amount
    amount: Amount


class Answer(BaseModel):
    """The model's JSON, checked field by field."""

    model_config = _CONFIG

    supplier_name: str | None
    supplier_vat_id: str | None
    invoice_number: str | None
    invoice_date: DateValue
    due_date: DateValue
    currency: Annotated[str | None, BeforeValidator(_currency)]
    po_number: str | None
    subtotal_amount: Amount
    tax_amount: Amount
    total_amount: Amount
    line_items: list[AnswerLineItem]

    def to_invoice(self) -> Invoice:
        return Invoice(
            supplier_name=self.supplier_name,
            supplier_tax_id=self.supplier_vat_id,
            invoice_number=self.invoice_number,
            invoice_date=self.invoice_date,
            due_date=self.due_date,
            currency=self.currency,
            po_number=self.po_number,
            subtotal=self.subtotal_amount,
            tax=self.tax_amount,
            total=self.total_amount,
            line_items=[
                LineItem(
                    description=item.description,
                    quantity=item.quantity,
                    unit_price=item.unit_price,
                    amount=item.amount,
                )
                for item in self.line_items
            ],
        )


class AnswerError(ValueError):
    """The answer cannot become an `Invoice`. `problems` lists each issue for the retry."""

    def __init__(self, problems: list[str]) -> None:
        super().__init__("; ".join(problems))
        self.problems = problems


def parse_answer(text: str) -> Invoice:
    """Turn the model's text into an `Invoice`, or raise `AnswerError` saying what is wrong."""
    body = text.strip()
    if match := _CODE_FENCE.match(body):
        body = match.group(1)
    if not body:
        raise AnswerError(["the answer is empty"])
    try:
        data: Any = json.loads(body, parse_float=Decimal)
    except json.JSONDecodeError as error:
        raise AnswerError([f"the answer is not valid JSON ({error.msg})"]) from error
    if not isinstance(data, dict):
        raise AnswerError(["the answer must be one JSON object"])
    try:
        return Answer.model_validate(data).to_invoice()
    except ValidationError as error:
        raise AnswerError(_problems(error)) from error


def _problems(error: ValidationError) -> list[str]:
    problems = []
    for item in error.errors():
        where = ".".join(str(part) for part in item["loc"]) or "answer"
        message = item["msg"].removeprefix("Value error, ")
        if item["type"] == "missing":
            message = "field is missing (use null if it is not on the invoice)"
        elif item["type"] == "extra_forbidden":
            message = "unknown field, remove it"
        problems.append(f"{where}: {message}")
    return problems
