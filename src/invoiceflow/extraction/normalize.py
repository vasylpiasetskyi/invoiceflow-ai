"""Turn printed invoice values into comparable ones.

Used by the eval harness to score "normalized match", and by extraction to clean
model output. Every parser returns `None` when the text is not parseable or is
ambiguous: it never guesses. Where a document's locale settles an ambiguity, the
caller passes it as a hint (`day_first`, `decimal_separator`).
"""

import re
import unicodedata
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from typing import Literal

DecimalSeparator = Literal[".", ","]

_MONTHS = {
    "jan": 1,
    "january": 1,
    "feb": 2,
    "february": 2,
    "mar": 3,
    "march": 3,
    "apr": 4,
    "april": 4,
    "may": 5,
    "jun": 6,
    "june": 6,
    "jul": 7,
    "july": 7,
    "aug": 8,
    "august": 8,
    "sep": 9,
    "sept": 9,
    "september": 9,
    "oct": 10,
    "october": 10,
    "nov": 11,
    "november": 11,
    "dec": 12,
    "december": 12,
}

_YEAR_FIRST = re.compile(r"(\d{4})([-/.])(\d{1,2})\2(\d{1,2})")
_YEAR_LAST = re.compile(r"(\d{1,2})([-/.])(\d{1,2})\2(\d{4})")
_ORDINAL = r"(?:st|nd|rd|th)?"
_DAY_MONTH_NAME = re.compile(rf"(\d{{1,2}}){_ORDINAL}[\s\-/.]+([a-z]+)\.?[\s\-/.,]+(\d{{4}})")
_MONTH_NAME_DAY = re.compile(rf"([a-z]+)\.?[\s\-/.]+(\d{{1,2}}){_ORDINAL},?\s+(\d{{4}})")

# Spaces (including no-break and thin spaces) and apostrophes only ever group thousands.
_GROUP_ONLY = re.compile(r"[\s'\u2019]")
_CURRENCY_CODE_START = re.compile(r"^[A-Za-z]{3}(?![A-Za-z])\s*")
_CURRENCY_CODE_END = re.compile(r"\s*(?<![A-Za-z])[A-Za-z]{3}$")
_CURRENCY_SYMBOLS = "€$£¥₴₹"
_NUMBER_BODY = re.compile(r"\d[\d.,_]*")
_ID_SEPARATORS = re.compile(r"[\s.\-_/#:]")
_NON_WORD = re.compile(r"[\W_]+")
_CENT = Decimal("0.01")


def parse_date(text: str, *, day_first: bool | None = None) -> date | None:
    """Parse a printed date.

    Accepts year-first numbers (`2026-03-14`), day-first dotted dates (`14.03.2026`),
    slash or dash dates (`14/03/2026`, `03/14/2026`) and English month names
    (`14 Mar 2026`, `March 14, 2026`). Slash and dash dates are ambiguous when both
    numbers are 12 or less; they need `day_first` then.
    """
    value = " ".join(text.split()).lower()

    if match := _YEAR_FIRST.fullmatch(value):
        year, _, month, day = match.groups()
        return _make_date(int(year), int(month), int(day))

    if match := _YEAR_LAST.fullmatch(value):
        first, separator, second, year = match.groups()
        a, b = int(first), int(second)
        if separator == ".":
            is_day_first = True
        elif day_first is not None:
            is_day_first = day_first
        elif a > 12 >= b:
            is_day_first = True
        elif b > 12 >= a:
            is_day_first = False
        elif a == b:
            is_day_first = True
        else:
            return None
        day, month = (a, b) if is_day_first else (b, a)
        return _make_date(int(year), month, day)

    if match := _DAY_MONTH_NAME.fullmatch(value):
        day_text, month_name, year = match.groups()
    elif match := _MONTH_NAME_DAY.fullmatch(value):
        month_name, day_text, year = match.groups()
    else:
        return None
    month = _MONTHS.get(month_name)
    if month is None:
        return None
    return _make_date(int(year), month, int(day_text))


def _make_date(year: int, month: int, day: int) -> date | None:
    try:
        return date(year, month, day)
    except ValueError:
        return None


def parse_amount(text: str, *, decimal_separator: DecimalSeparator | None = None) -> Decimal | None:
    """Parse a printed amount or quantity into an exact `Decimal`.

    Handles currency symbols and codes, thousand separators (`,` `.` space `'`),
    both `1,234.56` and `1.234,56`, and negatives as `-12.00` or `(12.00)`.
    A single separator followed by exactly three digits (`1,234`) is ambiguous
    without `decimal_separator`. The result is not rounded; see `round_money`.
    """
    value = text.strip().replace("\u2212", "-")
    negative = False
    if value.startswith("(") and value.endswith(")"):
        negative, value = True, value[1:-1].strip()

    value = value.strip(_CURRENCY_SYMBOLS + " ")
    value = _CURRENCY_CODE_END.sub("", _CURRENCY_CODE_START.sub("", value))
    if value.startswith("-") or value.endswith("-"):
        if negative:
            return None
        negative, value = True, value.removeprefix("-") if value[0] == "-" else value[:-1]
    value = value.strip(_CURRENCY_SYMBOLS + " ")

    value = _GROUP_ONLY.sub("_", value)
    if not _NUMBER_BODY.fullmatch(value) or not value[-1].isdigit():
        return None

    separator = _decimal_separator(value, decimal_separator)
    if separator == "?":
        return None
    if separator is None:
        integer_part, fraction = value, ""
    else:
        integer_part, fraction = value.rsplit(separator, 1)
    if not _valid_groups(integer_part):
        return None

    digits = integer_part.replace(",", "").replace(".", "").replace("_", "")
    number = Decimal(f"{digits}.{fraction}" if fraction else digits)
    return -number if negative else number


def _decimal_separator(value: str, hint: DecimalSeparator | None) -> str | None:
    """Return the decimal separator in `value`, None if it has none, "?" if unclear."""
    present = [char for char in value if char in ".,"]
    if not present:
        return None
    last = present[-1]
    if len(set(present)) == 2:
        if present.count(last) > 1 or (hint is not None and hint != last):
            return "?"
        return last
    if len(present) > 1:
        return None
    if hint is not None:
        return last if hint == last else None
    integer_part, fraction = value.rsplit(last, 1)
    if len(fraction) != 3 or integer_part.strip("_") in {"", "0"}:
        return last
    return "?"


def _valid_groups(integer_part: str) -> bool:
    """Check that thousand separators split the digits into groups of three."""
    groups = re.split(r"[.,_]", integer_part)
    if len(groups) == 1:
        return groups[0] != ""
    return 1 <= len(groups[0]) <= 3 and all(len(group) == 3 for group in groups[1:])


def round_money(value: Decimal) -> Decimal:
    """Round to cents, half up, for comparing money amounts."""
    return value.quantize(_CENT, rounding=ROUND_HALF_UP)


def normalize_id(text: str) -> str | None:
    """Normalize an invoice number, PO number or tax ID.

    Case and separators (spaces, dots, dashes, slashes, `#`, `:`) are ignored.
    Leading zeros are kept: `INV-0042` and `INV-42` stay different.
    """
    value = _ID_SEPARATORS.sub("", unicodedata.normalize("NFKC", text)).upper()
    return value or None


def normalize_name(text: str) -> str | None:
    """Normalize a company name: case, punctuation and extra spaces are ignored."""
    value = _NON_WORD.sub(" ", unicodedata.normalize("NFKC", text).casefold()).strip()
    return value or None
