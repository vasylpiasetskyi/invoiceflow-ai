from datetime import date
from decimal import Decimal

import pytest

from invoiceflow.extraction.normalize import (
    DecimalSeparator,
    normalize_id,
    normalize_name,
    parse_amount,
    parse_date,
    round_money,
)

MARCH_14 = date(2026, 3, 14)


@pytest.mark.parametrize(
    "text",
    [
        "2026-03-14",
        "2026-3-14",
        "2026/03/14",
        "2026.03.14",
        "14.03.2026",
        "14/03/2026",
        "03/14/2026",
        "14-03-2026",
        "14 Mar 2026",
        "14 March 2026",
        "14-MAR-2026",
        "14th March, 2026",
        "Mar 14, 2026",
        "March 14 2026",
        "Mar. 14, 2026",
        "  14   Mar  2026 ",
    ],
)
def test_parse_date_formats(text: str) -> None:
    assert parse_date(text) == MARCH_14


@pytest.mark.parametrize(
    "text",
    [
        "",
        "next Tuesday",
        "03/04/2026",  # 3 April or 4 March
        "03-04-2026",
        "2026-02-30",
        "30.02.2026",
        "03.14.2026",  # dots are always day first, and month 14 does not exist
        "14 Foo 2026",
        "14/03/26",  # two-digit years are not guessed
        "2026-03-14T10:00",
    ],
)
def test_parse_date_returns_none_instead_of_guessing(text: str) -> None:
    assert parse_date(text) is None


@pytest.mark.parametrize(
    ("day_first", "expected"),
    [(True, date(2026, 4, 3)), (False, date(2026, 3, 4))],
)
def test_parse_date_hint_settles_ambiguity(day_first: bool, expected: date) -> None:
    assert parse_date("03/04/2026", day_first=day_first) == expected


def test_parse_date_accepts_sept() -> None:
    assert parse_date("Sept 14, 2026") == date(2026, 9, 14)


def test_parse_date_same_day_and_month_is_not_ambiguous() -> None:
    assert parse_date("04/04/2026") == date(2026, 4, 4)


def test_parse_date_hint_does_not_override_dots() -> None:
    assert parse_date("03.04.2026", day_first=False) == date(2026, 4, 3)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("1234.56", "1234.56"),
        ("1,234.56", "1234.56"),
        ("1.234,56", "1234.56"),
        ("1 234,56", "1234.56"),
        ("1\u00a0234,56", "1234.56"),
        ("1\u202f234.56", "1234.56"),
        ("1'234.56", "1234.56"),
        ("1,234,567.89", "1234567.89"),
        ("1.234.567", "1234567"),
        ("1,234,567", "1234567"),
        ("1 234", "1234"),
        ("12,5", "12.5"),
        ("12.50", "12.50"),
        ("0,500", "0.500"),
        ("0.1234", "0.1234"),
        ("100", "100"),
        ("€1,234.56", "1234.56"),
        ("1.234,56 €", "1234.56"),
        ("£ 99.90", "99.90"),
        ("EUR 1.234,56", "1234.56"),
        ("1,234.56 USD", "1234.56"),
        ("USD1,234.56", "1234.56"),
        ("-12.00", "-12.00"),
        ("12.00-", "-12.00"),
        ("\u221212.00", "-12.00"),
        ("-€12.00", "-12.00"),
        ("€-12.00", "-12.00"),
        ("(1,200.00)", "-1200.00"),
    ],
)
def test_parse_amount(text: str, expected: str) -> None:
    result = parse_amount(text)

    assert result is not None
    assert str(result) == expected


@pytest.mark.parametrize(
    "text",
    [
        "",
        "abc",
        "about 100",
        "NaN",
        "1e5",
        "1,234",  # 1234 or 1.234
        "1.234",
        "12,34.56",  # bad grouping
        "12 34",
        "1,234.56.78",
        "1.234,56,78",
        "1.",
        ".50",
        "--12",
        "(-12.00)",
        "12.00 EURO",
    ],
)
def test_parse_amount_returns_none_instead_of_guessing(text: str) -> None:
    assert parse_amount(text) is None


@pytest.mark.parametrize(
    ("text", "separator", "expected"),
    [
        ("1,234", ".", "1234"),
        ("1,234", ",", "1.234"),
        ("1.234", ".", "1.234"),
        ("1.234", ",", "1234"),
        ("1.234,56", ",", "1234.56"),
        ("12,5", ",", "12.5"),
    ],
)
def test_parse_amount_hint_settles_ambiguity(
    text: str, separator: DecimalSeparator, expected: str
) -> None:
    assert str(parse_amount(text, decimal_separator=separator)) == expected


def test_parse_amount_hint_contradicting_the_text_is_not_parseable() -> None:
    assert parse_amount("1.234,56", decimal_separator=".") is None


@pytest.mark.parametrize(
    ("value", "expected"),
    [("12.345", "12.35"), ("12.344", "12.34"), ("100", "100.00"), ("-0.005", "-0.01")],
)
def test_round_money(value: str, expected: str) -> None:
    assert str(round_money(Decimal(value))) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("INV-2026-0042", "INV20260042"),
        ("inv 2026/0042", "INV20260042"),
        ("#INV.2026.0042", "INV20260042"),
        ("PO: 7781", "PO7781"),
        ("GB 123 456 789", "GB123456789"),
        ("de-123.456.789", "DE123456789"),
        ("\uff29\uff2e\uff36\uff11", "INV1"),  # full-width characters
    ],
)
def test_normalize_id(text: str, expected: str) -> None:
    assert normalize_id(text) == expected


def test_normalize_id_keeps_leading_zeros() -> None:
    assert normalize_id("INV-0042") != normalize_id("INV-42")


@pytest.mark.parametrize("text", ["", "  ", "- / ."])
def test_normalize_id_empty_is_none(text: str) -> None:
    assert normalize_id(text) is None


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Northwind Paper Works Ltd", "northwind paper works ltd"),
        ("  NORTHWIND   paper works, Ltd. ", "northwind paper works ltd"),
        ("Bäckerei Müller GmbH", "bäckerei müller gmbh"),
        ("Smith & Sons", "smith sons"),
        ("O'Neil_Trading", "o neil trading"),
    ],
)
def test_normalize_name(text: str, expected: str) -> None:
    assert normalize_name(text) == expected


@pytest.mark.parametrize("text", ["", "   ", "..."])
def test_normalize_name_empty_is_none(text: str) -> None:
    assert normalize_name(text) is None
