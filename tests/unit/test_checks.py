"""Business checks that need only the invoice: required fields, arithmetic, dates."""

from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from evals.dataset.models import DocumentTruth, ProblemKind
from invoiceflow.checks import (
    CHECKS_VERSION,
    CheckContext,
    CheckName,
    CheckReport,
    CheckResult,
    CheckSettings,
    Outcome,
    run_checks,
)
from invoiceflow.checks.base import money
from invoiceflow.checks.simple import check_arithmetic, check_date_sanity, check_required_fields
from invoiceflow.extraction.schema import Invoice, LineItem

TODAY = date(2026, 12, 19)
CONTEXT = CheckContext(today=TODAY)
DATASET = Path(__file__).resolve().parents[2] / "evals" / "dataset" / "v1" / "documents"


def line(quantity: str, unit_price: str, amount: str, description: str = "Item") -> LineItem:
    return LineItem(
        description=description,
        quantity=Decimal(quantity),
        unit_price=Decimal(unit_price),
        amount=Decimal(amount),
    )


def invoice(**changes: Any) -> Invoice:
    """A clean invoice: every check passes."""
    values: dict[str, Any] = {
        "supplier_name": "Quellmark Logistics Ltd",
        "supplier_tax_id": "GB068124158",
        "invoice_number": "A004913",
        "invoice_date": date(2026, 11, 20),
        "due_date": date(2026, 12, 20),
        "currency": "GBP",
        "po_number": "PO-2026-07041",
        "subtotal": Decimal("223.86"),
        "tax": Decimal("44.77"),
        "total": Decimal("268.63"),
        "line_items": [line("2", "99.93", "199.86"), line("1.5", "16.00", "24.00")],
    }
    values.update(changes)
    return Invoice(**values)


def reasons(result: CheckResult) -> list[str]:
    return result.reasons


# The whole run -----------------------------------------------------------------------


def test_a_clean_invoice_passes_every_check() -> None:
    report = run_checks(invoice(), CONTEXT)

    assert report.version == CHECKS_VERSION
    assert [result.name for result in report.results] == [
        CheckName.REQUIRED_FIELDS,
        CheckName.ARITHMETIC,
        CheckName.DATE_SANITY,
    ]
    assert all(result.outcome is Outcome.PASSED for result in report.results)
    assert report.failed() == []


def test_a_report_round_trips_through_json() -> None:
    report = run_checks(invoice(total=Decimal("300.00"), due_date=None), CONTEXT)

    stored = report.model_dump(mode="json")
    assert CheckReport.model_validate(stored) == report
    assert report.failed() == [CheckName.REQUIRED_FIELDS, CheckName.ARITHMETIC]


# Required fields ---------------------------------------------------------------------


def test_every_missing_required_field_is_named() -> None:
    result = check_required_fields(
        invoice(supplier_tax_id=None, due_date=None, po_number=None), CONTEXT
    )

    assert result.outcome is Outcome.FAILED
    assert reasons(result) == [
        "supplier tax ID is missing",
        "due date is missing",
        "PO number is missing",
    ]


def test_subtotal_and_tax_are_not_required() -> None:
    result = check_required_fields(invoice(subtotal=None, tax=None), CONTEXT)
    assert result.outcome is Outcome.PASSED


# Arithmetic --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("changes", "expected"),
    [
        (
            {"total": Decimal("278.63")},
            ["total 278.63 is not subtotal 223.86 + tax 44.77 = 268.63"],
        ),
        (
            {"subtotal": Decimal("199.86"), "tax": Decimal("39.97"), "total": Decimal("239.83")},
            ["subtotal 199.86 is not the sum of the lines 223.86"],
        ),
        (
            {"line_items": [line("2", "99.93", "199.86"), line("1.5", "16.00", "25.00")]},
            [
                "line 2: 1.5 x 16.00 = 24.00, not 25.00",
                "subtotal 223.86 is not the sum of the lines 224.86",
            ],
        ),
    ],
)
def test_arithmetic_errors_are_explained(changes: dict[str, Any], expected: list[str]) -> None:
    result = check_arithmetic(invoice(**changes), CONTEXT)

    assert result.outcome is Outcome.FAILED
    assert reasons(result) == expected


@pytest.mark.parametrize("off_by", ["0.01", "-0.01", "0.005"])
def test_a_cent_of_rounding_passes(off_by: str) -> None:
    total = Decimal("268.63") + Decimal(off_by)
    assert check_arithmetic(invoice(total=total), CONTEXT).outcome is Outcome.PASSED


@pytest.mark.parametrize("off_by", ["0.02", "-0.02", "0.10"])
def test_more_than_the_tolerance_fails(off_by: str) -> None:
    total = Decimal("268.63") + Decimal(off_by)
    assert check_arithmetic(invoice(total=total), CONTEXT).outcome is Outcome.FAILED


def test_the_tolerance_comes_from_the_settings() -> None:
    loose = CheckContext(today=TODAY, settings=CheckSettings(amount_tolerance=Decimal("0.50")))
    off = invoice(total=Decimal("269.00"))

    assert check_arithmetic(off, CONTEXT).outcome is Outcome.FAILED
    assert check_arithmetic(off, loose).outcome is Outcome.PASSED


def test_a_line_amount_rounded_to_cents_passes() -> None:
    # 3 x 0.333 = 0.999, printed as 1.00
    rounded = invoice(
        line_items=[line("3", "0.333", "1.00")],
        subtotal=Decimal("1.00"),
        tax=Decimal("0.20"),
        total=Decimal("1.20"),
    )
    assert check_arithmetic(rounded, CONTEXT).outcome is Outcome.PASSED


def test_missing_amounts_are_left_out_of_the_comparison() -> None:
    # No tax: only the line and the subtotal comparisons can run, and they pass.
    assert check_arithmetic(invoice(tax=None), CONTEXT).outcome is Outcome.PASSED
    # A line without an amount: the lines cannot be summed, the rest is still checked.
    partial = invoice(
        line_items=[line("2", "99.93", "199.86"), LineItem(description="Item", quantity=None)],
        total=Decimal("300.00"),
    )
    assert reasons(check_arithmetic(partial, CONTEXT)) == [
        "total 300.00 is not subtotal 223.86 + tax 44.77 = 268.63"
    ]


def test_nothing_to_compare_is_skipped() -> None:
    bare = invoice(line_items=[], subtotal=None, tax=None)

    result = check_arithmetic(bare, CONTEXT)

    assert result.outcome is Outcome.SKIPPED
    assert reasons(result) == ["no amounts to compare"]


# Dates -------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("changes", "expected"),
    [
        (
            {"invoice_date": date(2026, 12, 20), "due_date": date(2027, 1, 19)},
            ["invoice date 2026-12-20 is after today (2026-12-19)"],
        ),
        (
            {"invoice_date": date(2025, 12, 18), "due_date": date(2026, 1, 17)},
            ["invoice date 2025-12-18 is more than 365 days before today (2026-12-19)"],
        ),
        (
            {"due_date": date(2026, 11, 19)},
            ["due date 2026-11-19 is before the invoice date 2026-11-20"],
        ),
        (
            {"due_date": date(2027, 3, 21)},
            [
                "due date 2027-03-21 is 121 days after the invoice date; "
                "the longest accepted term is 120 days"
            ],
        ),
    ],
)
def test_date_problems_are_explained(changes: dict[str, Any], expected: list[str]) -> None:
    result = check_date_sanity(invoice(**changes), CONTEXT)

    assert result.outcome is Outcome.FAILED
    assert reasons(result) == expected


@pytest.mark.parametrize(
    "changes",
    [
        {"invoice_date": TODAY, "due_date": TODAY},  # issued and due today
        {"invoice_date": date(2025, 12, 19), "due_date": date(2026, 1, 19)},  # 365 days old
        {"due_date": date(2027, 3, 20)},  # exactly 120 days
        {"due_date": None},  # the required-fields check reports it
    ],
)
def test_dates_at_the_limits_pass(changes: dict[str, Any]) -> None:
    assert check_date_sanity(invoice(**changes), CONTEXT).outcome is Outcome.PASSED


def test_no_invoice_date_is_skipped() -> None:
    result = check_date_sanity(invoice(invoice_date=None), CONTEXT)
    assert (result.outcome, reasons(result)) == (Outcome.SKIPPED, ["no invoice date"])


# Formatting --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "shown"),
    [("5", "5.00"), ("24.000", "24.00"), ("0.999", "0.999"), ("1E+2", "100.00")],
)
def test_money_shows_cents_unless_they_hide_a_difference(value: str, shown: str) -> None:
    assert money(Decimal(value)) == shown


# Against dataset v1 ------------------------------------------------------------------


def dataset() -> list[DocumentTruth]:
    return [
        DocumentTruth.model_validate_json(path.read_text())
        for path in sorted(DATASET.glob("*.json"))
    ]


def test_on_the_dataset_truth_each_check_flags_exactly_its_injected_problem() -> None:
    """On the printed values, these checks have no false alarms and miss nothing."""
    expected = {
        CheckName.REQUIRED_FIELDS: ProblemKind.MISSING_FIELD,
        CheckName.ARITHMETIC: ProblemKind.WRONG_TOTAL,
    }
    context = CheckContext(today=date(2026, 12, 31))
    for document in dataset():
        failed = set(run_checks(document.invoice, context).failed())
        injected = {problem.kind for problem in document.problems}
        for name, kind in expected.items():
            assert (name in failed) == (kind in injected), (document.doc_id, name)
        assert CheckName.DATE_SANITY not in failed, document.doc_id
