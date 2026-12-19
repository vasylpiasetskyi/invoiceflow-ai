"""Business checks: required fields, arithmetic, dates, PO match and duplicates."""

import json
from dataclasses import replace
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
    KnownInvoice,
    Outcome,
    PurchaseOrderInfo,
    PurchaseOrderLineInfo,
    SupplierInfo,
    VendorMaster,
    invoice_keys,
    run_checks,
)
from invoiceflow.checks.base import money
from invoiceflow.checks.matching import check_duplicate, check_po_match
from invoiceflow.checks.simple import check_arithmetic, check_date_sanity, check_required_fields
from invoiceflow.extraction.schema import Invoice, LineItem

TODAY = date(2026, 12, 19)
QUELLMARK = SupplierInfo("sup-03", "Quellmark Logistics Ltd", "GB068124158", "GBP")
MARROWGATE = SupplierInfo("sup-01", "Marrowgate Office Supplies Ltd", "GB706690743", "GBP")
PO = PurchaseOrderInfo(
    po_number="PO-2026-07041",
    supplier_code="sup-03",
    currency="GBP",
    lines=(
        PurchaseOrderLineInfo("Pallet transport", Decimal(2), Decimal("99.93")),
        PurchaseOrderLineInfo("Handling fee", Decimal("1.5"), Decimal("16.00")),
    ),
)
OTHER_PO = PurchaseOrderInfo(
    "PO-2026-07099", "sup-01", "GBP", (PurchaseOrderLineInfo("Paper", Decimal(1), Decimal(5)),)
)
VENDOR = VendorMaster([QUELLMARK, MARROWGATE], [PO, OTHER_PO])
CONTEXT = CheckContext(today=TODAY, vendor=VENDOR)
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
        "line_items": [
            line("2", "99.93", "199.86", "Pallet transport"),
            line("1.5", "16.00", "24.00", "Handling fee"),
        ],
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
        CheckName.PO_MATCH,
        CheckName.DUPLICATE,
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


@pytest.mark.parametrize("off_by", ["0.01", "-0.01"])
def test_a_cent_of_rounding_passes(off_by: str) -> None:
    total = Decimal("268.63") + Decimal(off_by)
    assert check_arithmetic(invoice(total=total), CONTEXT).outcome is Outcome.PASSED


@pytest.mark.parametrize("off_by", ["0.02", "-0.02", "0.10"])
def test_more_than_the_tolerance_fails(off_by: str) -> None:
    total = Decimal("268.63") + Decimal(off_by)
    assert check_arithmetic(invoice(total=total), CONTEXT).outcome is Outcome.FAILED


def test_the_tolerance_comes_from_the_settings() -> None:
    loose = CheckContext(
        today=TODAY, vendor=VENDOR, settings=CheckSettings(amount_tolerance=Decimal("0.50"))
    )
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


def test_an_amount_with_too_many_decimals_fails() -> None:
    # Misread as 44.775 and 268.635: the sums still agree within a cent.
    misread = invoice(tax=Decimal("44.775"), total=Decimal("268.635"))
    assert reasons(check_arithmetic(misread, CONTEXT)) == [
        "tax 44.775 has more than 2 decimals",
        "total 268.635 has more than 2 decimals",
    ]


def test_trailing_zeros_and_precise_unit_prices_pass() -> None:
    precise = invoice(
        line_items=[line("2", "99.9300", "199.8600"), line("1.5", "16.004", "24.00")],
        subtotal=Decimal("223.860"),
    )
    assert check_arithmetic(precise, CONTEXT).outcome is Outcome.PASSED


def test_decimals_follow_the_currency() -> None:
    yen = invoice(
        currency="JPY",
        line_items=[line("2", "1000", "2000")],
        subtotal=Decimal(2000),
        tax=Decimal("200.5"),
        total=Decimal("2200.5"),
    )
    assert reasons(check_arithmetic(yen, CONTEXT)) == [
        "tax 200.5 has more than 0 decimals",
        "total 2200.5 has more than 0 decimals",
    ]


def test_too_many_decimals_fails_even_with_nothing_to_compare() -> None:
    bare = invoice(line_items=[], subtotal=None, tax=None, total=Decimal("10.001"))
    assert reasons(check_arithmetic(bare, CONTEXT)) == ["total 10.001 has more than 2 decimals"]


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


def dataset_vendor() -> VendorMaster:
    root = DATASET.parent
    suppliers = json.loads((root / "suppliers.json").read_text())
    orders = json.loads((root / "purchase_orders.json").read_text())
    return VendorMaster(
        [SupplierInfo(s["supplier_id"], s["name"], s["tax_id"], s["currency"]) for s in suppliers],
        [
            PurchaseOrderInfo(
                po["po_number"],
                po["supplier_id"],
                po["currency"],
                tuple(
                    PurchaseOrderLineInfo(
                        line["description"], Decimal(line["quantity"]), Decimal(line["unit_price"])
                    )
                    for line in po["lines"]
                ),
            )
            for po in orders
        ],
    )


def test_on_the_dataset_truth_each_check_flags_exactly_its_injected_problem() -> None:
    """On the printed values, the checks have no false alarms and miss nothing.

    Documents run in order, each seeing the ones before it, as uploads would."""
    expected = {
        CheckName.REQUIRED_FIELDS: ProblemKind.MISSING_FIELD,
        CheckName.ARITHMETIC: ProblemKind.WRONG_TOTAL,
        CheckName.PO_MATCH: ProblemKind.PO_MISMATCH,
        CheckName.DUPLICATE: ProblemKind.DUPLICATE,
    }
    vendor = dataset_vendor()
    seen: list[KnownInvoice] = []
    for document in dataset():
        context = CheckContext(today=date(2026, 12, 31), vendor=vendor, earlier=tuple(seen))
        failed = set(run_checks(document.invoice, context).failed())
        injected = {problem.kind for problem in document.problems}
        for name, kind in expected.items():
            assert (name in failed) == (kind in injected), (document.doc_id, name)
        assert CheckName.DATE_SANITY not in failed, document.doc_id
        keys = invoice_keys(document.invoice, vendor)
        seen.append(KnownInvoice(document.doc_id, document.doc_id, keys))


# PO match ----------------------------------------------------------------------------


def po_findings(**changes: Any) -> list[str]:
    result = check_po_match(invoice(**changes), CONTEXT)
    assert result.outcome is Outcome.FAILED
    return reasons(result)


def test_a_po_number_written_differently_still_matches() -> None:
    result = check_po_match(invoice(po_number="po 2026 07041"), CONTEXT)
    assert result.outcome is Outcome.PASSED


def test_no_po_number_is_skipped() -> None:
    result = check_po_match(invoice(po_number=None), CONTEXT)
    assert (result.outcome, reasons(result)) == (Outcome.SKIPPED, ["no PO number"])


def test_an_unknown_po_fails() -> None:
    assert po_findings(po_number="PO-1") == ["PO PO-1 is not in the purchase orders"]


def test_a_po_of_another_supplier_fails() -> None:
    assert po_findings(po_number="PO-2026-07099", line_items=[]) == [
        "PO PO-2026-07099 belongs to Marrowgate Office Supplies Ltd, not to Quellmark Logistics Ltd"
    ]


def test_an_unknown_supplier_fails() -> None:
    assert po_findings(supplier_name="Nobody Ltd", supplier_tax_id="XX1") == [
        "supplier 'Nobody Ltd' is not in the vendor master"
    ]


def test_a_tax_id_other_than_the_vendor_masters_fails() -> None:
    # A model may read the buyer's tax ID as the supplier's; the name still finds the
    # supplier, so only the tax ID is reported.
    misread = invoice(supplier_tax_id="GB418229057", supplier_name="QUELLMARK LOGISTICS LTD.")
    assert reasons(check_po_match(misread, CONTEXT)) == [
        "supplier tax ID GB418229057 is not the vendor master's GB068124158"
    ]


def test_a_labelled_tax_id_fails() -> None:
    # The prompt asks for the ID without its label; "VAT GB..." is a different ID.
    assert po_findings(supplier_tax_id="VAT GB068124158") == [
        "supplier tax ID VAT GB068124158 is not the vendor master's GB068124158"
    ]


@pytest.mark.parametrize("written", ["GB 068 124 158", "gb068124158", "GB-068-124-158"])
def test_a_tax_id_written_differently_passes(written: str) -> None:
    result = check_po_match(invoice(supplier_tax_id=written), CONTEXT)
    assert result.outcome is Outcome.PASSED


def test_no_tax_id_on_the_invoice_or_in_the_vendor_master_is_not_compared() -> None:
    assert check_po_match(invoice(supplier_tax_id=None), CONTEXT).outcome is Outcome.PASSED
    untaxed = replace(QUELLMARK, tax_id=None)
    context = CheckContext(today=TODAY, vendor=VendorMaster([untaxed], [PO]))
    assert check_po_match(invoice(), context).outcome is Outcome.PASSED


def test_another_currency_fails() -> None:
    assert po_findings(currency="EUR") == ["currency EUR differs from the PO's GBP"]


def test_a_line_not_on_the_po_fails() -> None:
    extra = [*invoice().line_items, line("1", "5.00", "5.00", "Fuel surcharge")]
    assert po_findings(line_items=extra) == ["line 3 'Fuel surcharge' is not on PO PO-2026-07041"]


@pytest.mark.parametrize(
    ("billed", "expected"),
    [
        (line("3", "99.93", "299.79", "Pallet transport"), "line 1 quantity 3 is 50.0% above"),
        (
            line("2", "109.92", "219.84", "Pallet transport"),
            "line 1 unit price 109.92 is 10.0% above",
        ),
    ],
)
def test_billing_above_the_po_fails(billed: LineItem, expected: str) -> None:
    [finding] = po_findings(line_items=[billed, invoice().line_items[1]])
    assert finding.startswith(expected)


@pytest.mark.parametrize(
    "billed",
    [
        line("1", "99.93", "99.93", "Pallet transport"),  # partial delivery
        line("2", "90.00", "180.00", "Pallet transport"),  # cheaper than ordered
        line("2", "101.92", "203.84", "pallet  TRANSPORT"),  # +1.99%, within 2%
        line("2.1", "99.93", "209.85", "Pallet transport"),  # +5%, within 5%
    ],
)
def test_billing_within_the_po_passes(billed: LineItem) -> None:
    result = check_po_match(invoice(line_items=[billed, invoice().line_items[1]]), CONTEXT)
    assert result.outcome is Outcome.PASSED


def test_the_tolerances_come_from_the_settings() -> None:
    strict = CheckContext(
        today=TODAY,
        vendor=VENDOR,
        settings=CheckSettings(po_price_tolerance_percent=Decimal(0)),
    )
    billed = [line("2", "100.00", "200.00", "Pallet transport"), invoice().line_items[1]]

    assert check_po_match(invoice(line_items=billed), CONTEXT).outcome is Outcome.PASSED
    assert check_po_match(invoice(line_items=billed), strict).outcome is Outcome.FAILED


# Duplicates --------------------------------------------------------------------------


def earlier(document_id: str, **changes: Any) -> KnownInvoice:
    return KnownInvoice(
        document_id=document_id,
        reference=f"{document_id}.pdf",
        keys=invoice_keys(invoice(**changes), VENDOR),
    )


def with_history(*known: KnownInvoice, document_id: str = "this") -> CheckContext:
    return CheckContext(today=TODAY, vendor=VENDOR, earlier=known, document_id=document_id)


def test_the_same_supplier_and_number_is_a_duplicate() -> None:
    context = with_history(earlier("first", invoice_number="a-004913"))

    result = check_duplicate(invoice(), context)

    assert result.outcome is Outcome.FAILED
    assert reasons(result) == ["same supplier and invoice number A004913 as first.pdf"]


def test_the_same_number_from_another_supplier_is_not_a_duplicate() -> None:
    context = with_history(
        earlier("other", supplier_name="Marrowgate Office Supplies Ltd", supplier_tax_id=None)
    )
    assert check_duplicate(invoice(), context).outcome is Outcome.PASSED


def test_the_same_total_within_the_window_is_a_possible_duplicate() -> None:
    context = with_history(earlier("first", invoice_number="B1", invoice_date=date(2026, 11, 14)))

    assert reasons(check_duplicate(invoice(), context)) == [
        "possible duplicate: same supplier and total 268.63 as first.pdf, 6 days apart"
    ]


@pytest.mark.parametrize(
    "changes",
    [
        {"invoice_number": "B1", "invoice_date": date(2026, 11, 12)},  # 8 days apart
        {"invoice_number": "B1", "total": Decimal("268.64")},  # another total
    ],
)
def test_other_invoices_of_the_same_supplier_are_not_duplicates(changes: dict[str, Any]) -> None:
    context = with_history(earlier("first", **changes))
    assert check_duplicate(invoice(), context).outcome is Outcome.PASSED


def test_a_document_never_matches_itself() -> None:
    context = with_history(earlier("this"), document_id="this")
    assert check_duplicate(invoice(), context).outcome is Outcome.PASSED


def test_duplicates_of_a_supplier_outside_the_vendor_master_are_found() -> None:
    unknown = {"supplier_name": "Nobody Ltd", "supplier_tax_id": "XX 1"}
    context = with_history(earlier("first", **unknown))

    result = check_duplicate(invoice(supplier_name="NOBODY LTD", supplier_tax_id="xx1"), context)

    assert result.outcome is Outcome.FAILED


def test_no_supplier_is_skipped() -> None:
    result = check_duplicate(invoice(supplier_name=None, supplier_tax_id=None), CONTEXT)
    assert (result.outcome, reasons(result)) == (Outcome.SKIPPED, ["no supplier to compare"])


def test_the_supplier_key_prefers_the_vendor_code() -> None:
    assert invoice_keys(invoice(), VENDOR).supplier_key == "code:sup-03"
    unknown = invoice(supplier_name="Nobody Ltd", supplier_tax_id=" xx-1 ")
    assert invoice_keys(unknown, VENDOR).supplier_key == "tax:XX1"
    assert invoice_keys(invoice(supplier_tax_id=None, supplier_name="Nobody, Ltd"), VENDOR) == (
        invoice_keys(invoice(supplier_tax_id=None, supplier_name="nobody ltd"), VENDOR)
    )
