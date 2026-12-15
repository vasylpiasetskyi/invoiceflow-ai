from datetime import date
from decimal import Decimal
from typing import Any

import pytest

from evals.dataset.build import DATASETS
from evals.dataset.models import DocumentTruth, ProblemKind
from evals.metrics import (
    FIELDS,
    Ratio,
    correct_line_items,
    field_matches,
    percentile,
    score_model,
    wilson_interval,
)
from evals.predictions import Prediction, Route
from invoiceflow.extraction.schema import Invoice, LineItem


def load_v1() -> list[DocumentTruth]:
    paths = sorted((DATASETS / "v1" / "documents").glob("*.json"))
    return [DocumentTruth.model_validate_json(path.read_text()) for path in paths]


V1 = load_v1()
CLEAN = [doc for doc in V1 if not doc.problems]


def predict(truth: DocumentTruth, invoice: Invoice | None = None, **extra: Any) -> Prediction:
    return Prediction(
        doc_id=truth.doc_id,
        model="test-model",
        prompt_version="p0",
        invoice=truth.invoice if invoice is None and "failed" not in extra else invoice,
        **{key: value for key, value in extra.items() if key != "failed"},
    )


def perfect(truths: list[DocumentTruth]) -> dict[str, Prediction]:
    return {truth.doc_id: predict(truth) for truth in truths}


def edit(truth: DocumentTruth, **changes: Any) -> Invoice:
    return truth.invoice.model_copy(update=changes)


def row(description: str, quantity: str, price: str, amount: str) -> LineItem:
    return LineItem(
        description=description,
        quantity=Decimal(quantity),
        unit_price=Decimal(price),
        amount=Decimal(amount),
    )


# Wilson ---------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("successes", "total", "low", "high"),
    [
        (5, 10, 0.2366, 0.7634),
        (0, 10, 0.0, 0.2775),
        (10, 10, 0.7225, 1.0),
        (1, 1, 0.2065, 1.0),
        (0, 1, 0.0, 0.7935),
        (90, 100, 0.8256, 0.9448),
    ],
)
def test_wilson_reference_values(successes: int, total: int, low: float, high: float) -> None:
    interval = wilson_interval(successes, total)

    assert interval is not None
    assert interval == pytest.approx((low, high), abs=1e-4)


def test_wilson_without_data_is_not_available() -> None:
    assert wilson_interval(0, 0) is None
    assert Ratio(0, 0).value is None
    assert Ratio(0, 0).interval is None


def test_wilson_rejects_impossible_counts() -> None:
    with pytest.raises(ValueError, match="between"):
        wilson_interval(11, 10)


def test_ratio_value() -> None:
    assert Ratio(3, 4).value == 0.75


# Percentiles ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("values", "p", "expected"),
    [
        ([40.0, 10.0, 30.0, 20.0], 50, 20.0),
        ([40.0, 10.0, 30.0, 20.0], 95, 40.0),
        ([7.0], 95, 7.0),
        (list(map(float, range(1, 101))), 95, 95.0),
        ([], 50, None),
    ],
)
def test_percentile_nearest_rank(values: list[float], p: float, expected: float | None) -> None:
    assert percentile(values, p) == expected


# Field matching -------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "truth", "predicted", "expected"),
    [
        ("invoice_number", None, None, (True, True)),
        ("invoice_number", None, "INV-1", (False, False)),
        ("invoice_number", "INV-1", None, (False, False)),
        ("invoice_number", "INV-1", "INV-1", (True, True)),
        ("invoice_number", "INV-2026-0042", "inv 2026/0042", (False, True)),
        ("invoice_number", "INV-0042", "INV-42", (False, False)),
        ("supplier_name", "Fenwold Consulting Inc.", "FENWOLD CONSULTING INC", (False, True)),
        ("total", Decimal("1234.5"), Decimal("1234.50"), (True, True)),
        ("total", Decimal("1234.50"), Decimal("1234.504"), (False, True)),
        ("total", Decimal("1234.50"), Decimal("1234.51"), (False, False)),
        ("invoice_date", date(2026, 3, 4), date(2026, 4, 3), (False, False)),
        ("currency", "EUR", "EUR", (True, True)),
    ],
)
def test_field_matches(name: str, truth: Any, predicted: Any, expected: tuple[bool, bool]) -> None:
    assert field_matches(name, truth, predicted) == expected


# Line items -----------------------------------------------------------------------------

TRUTH_ROWS = [
    row("Toner cartridge, black", "2", "50.00", "100.00"),
    row("Paper towels, case", "3", "10.00", "30.00"),
    row("Headset, mono", "1", "80.00", "80.00"),
]


@pytest.mark.parametrize(
    ("predicted", "expected"),
    [
        (TRUTH_ROWS, 3),
        (list(reversed(TRUTH_ROWS)), 3),  # order does not matter
        ([row("TONER CARTRIDGE BLACK", "2", "50", "100"), *TRUTH_ROWS[1:]], 3),
        ([TRUTH_ROWS[0], row("Paper towels, case", "4", "10.00", "40.00"), TRUTH_ROWS[2]], 2),
        (TRUTH_ROWS[:2], 2),  # a row left out
        ([*TRUTH_ROWS, row("Delivery", "1", "5.00", "5.00")], 3),  # an invented row
        ([TRUTH_ROWS[0], TRUTH_ROWS[0]], 1),  # one truth row pairs only once
        ([], 0),
    ],
)
def test_correct_line_items(predicted: list[LineItem], expected: int) -> None:
    assert correct_line_items(TRUTH_ROWS, predicted) == expected


def test_line_item_pairing_is_one_to_one_with_repeated_descriptions() -> None:
    truth = [row("Courier", "1", "10.00", "10.00"), row("Courier", "2", "10.00", "20.00")]
    predicted = [row("Courier", "2", "10.00", "20.00"), row("Courier", "1", "10.00", "10.00")]

    # Pairing takes the first unpaired truth row with the same description, so swapped
    # rows pair with the wrong partner. The rule is strict and stated in the report.
    assert correct_line_items(truth, predicted) == 0


# Whole-model scoring --------------------------------------------------------------------


def test_perfect_predictions_score_100_percent_everywhere() -> None:
    metrics = score_model(V1, perfect(V1))

    assert metrics.documents == len(V1) == 150
    assert metrics.failed_extractions == 0
    for score in metrics.fields:
        assert score.exact == Ratio(150, 150), score.field
        assert score.normalized == Ratio(150, 150), score.field
    assert metrics.line_items.precision.value == 1.0
    assert metrics.line_items.recall.value == 1.0
    assert metrics.line_items.f1 == 1.0
    assert metrics.header_all_correct == Ratio(150, 150)
    assert metrics.document_all_correct == Ratio(150, 150)


def test_parts_a_predictions_file_does_not_have_are_not_available() -> None:
    metrics = score_model(V1, perfect(V1))

    assert metrics.checks is None
    assert metrics.routing is None
    assert metrics.cost_latency.total_cost_usd is None
    assert metrics.cost_latency.mean_cost_usd is None
    assert metrics.cost_latency.latency_p50_ms is None


def test_broken_predictions_give_hand_computed_numbers() -> None:
    first, second, third, fourth = CLEAN[:4]
    lowercase_name = (second.invoice.supplier_name or "").lower()
    predictions = {
        first.doc_id: predict(first),
        # Name differs only in case (normalized match), total is wrong.
        second.doc_id: predict(
            second,
            edit(second, supplier_name=lowercase_name, total=Decimal("0.01")),
        ),
        third.doc_id: predict(third, failed=True),
        # fourth has no prediction at all
    }

    metrics = score_model([first, second, third, fourth], predictions)
    fields = {score.field: score for score in metrics.fields}

    assert metrics.failed_extractions == 2
    assert fields["supplier_name"].exact == Ratio(1, 4)
    assert fields["supplier_name"].normalized == Ratio(2, 4)
    assert fields["total"].exact == Ratio(1, 4)
    assert fields["total"].normalized == Ratio(1, 4)
    for name in set(FIELDS) - {"supplier_name", "total"}:
        assert fields[name].normalized == Ratio(2, 4), name
    rows = [len(doc.invoice.line_items) for doc in (first, second, third, fourth)]
    assert metrics.line_items.correct == rows[0] + rows[1]
    assert metrics.line_items.predicted == rows[0] + rows[1]
    assert metrics.line_items.truth == sum(rows)
    assert metrics.header_all_correct == Ratio(1, 4)
    assert metrics.document_all_correct == Ratio(1, 4)


def test_hallucinated_value_for_a_missing_field_is_wrong() -> None:
    truth = next(d for d in V1 if d.problems and d.problems[0].kind == "missing_field")
    missing = next(name for name in FIELDS if getattr(truth.invoice, name) is None)
    invented_value: Any = date(2026, 1, 1) if missing.endswith("_date") else "INVENTED-1"

    honest = score_model([truth], perfect([truth]))
    invented = score_model(
        [truth], {truth.doc_id: predict(truth, edit(truth, **{missing: invented_value}))}
    )

    assert next(s for s in honest.fields if s.field == missing).normalized == Ratio(1, 1)
    assert next(s for s in invented.fields if s.field == missing).normalized == Ratio(0, 1)
    assert invented.document_all_correct == Ratio(0, 1)


def test_one_wrong_line_item_makes_the_document_wrong_but_not_the_header() -> None:
    truth = next(doc for doc in CLEAN if len(doc.invoice.line_items) >= 2)
    lines = list(truth.invoice.line_items)
    lines[0] = lines[0].model_copy(update={"amount": Decimal("0.01")})

    metrics = score_model([truth], {truth.doc_id: predict(truth, edit(truth, line_items=lines))})

    assert metrics.header_all_correct == Ratio(1, 1)
    assert metrics.document_all_correct == Ratio(0, 1)
    assert metrics.line_items.correct == len(lines) - 1


def test_checks_precision_and_recall_per_problem_kind() -> None:
    wrong_totals = [d for d in V1 if d.problems and d.problems[0].kind == "wrong_total"][:2]
    duplicate = next(d for d in V1 if d.problems and d.problems[0].kind == "duplicate")
    clean = CLEAN[0]
    predictions = {
        wrong_totals[0].doc_id: predict(wrong_totals[0], problems=[ProblemKind.WRONG_TOTAL]),
        wrong_totals[1].doc_id: predict(wrong_totals[1], problems=[]),  # missed
        duplicate.doc_id: predict(duplicate, problems=[ProblemKind.DUPLICATE]),
        clean.doc_id: predict(clean, problems=[ProblemKind.WRONG_TOTAL]),  # false alarm
    }

    metrics = score_model([*wrong_totals, duplicate, clean], predictions)
    assert metrics.checks is not None
    checks = {score.kind: score for score in metrics.checks}

    assert checks[ProblemKind.WRONG_TOTAL].precision == Ratio(1, 2)
    assert checks[ProblemKind.WRONG_TOTAL].recall == Ratio(1, 2)
    assert checks[ProblemKind.DUPLICATE].precision == Ratio(1, 1)
    assert checks[ProblemKind.DUPLICATE].recall == Ratio(1, 1)
    # Nothing flagged and nothing to find: not available, not 0% or 100%.
    assert checks[ProblemKind.MISSING_FIELD].precision.value is None
    assert checks[ProblemKind.MISSING_FIELD].recall.value is None


def test_routing_numbers() -> None:
    a, b, c, d, e = CLEAN[:5]
    wrong = {"total": Decimal("0.01")}
    routes: list[tuple[DocumentTruth, Invoice | None, Route | None]] = [
        (a, None, "auto_approved"),  # right, approved
        (b, edit(b, **wrong), "auto_approved"),  # wrong, slipped through
        (c, edit(c, **wrong), "needs_review"),  # wrong, caught
        (d, None, "needs_review"),  # right, reviewed anyway
        (e, edit(e, **wrong), None),  # wrong, no route: counts as failed, so caught
    ]
    predictions = {
        truth.doc_id: predict(truth, invoice, route=route) for truth, invoice, route in routes
    }

    routing = score_model([a, b, c, d, e], predictions).routing

    assert routing is not None
    assert routing.auto_approved == Ratio(2, 5)
    assert routing.wrong_caught == Ratio(2, 3)
    assert routing.auto_approved_wrong == Ratio(1, 2)


def test_cost_and_latency() -> None:
    docs = CLEAN[:4]
    values = [("0.0010", 900.0), ("0.0030", 1100.0), ("0.0020", 4000.0), (None, None)]
    predictions = {
        doc.doc_id: predict(
            doc,
            cost_usd=None if cost is None else Decimal(cost),
            latency_ms=latency,
        )
        for doc, (cost, latency) in zip(docs, values, strict=True)
    }

    cost = score_model(docs, predictions).cost_latency

    assert cost.documents_with_cost == 3
    assert cost.total_cost_usd == Decimal("0.0060")
    assert cost.mean_cost_usd == Decimal("0.0020")
    assert cost.latency_p50_ms == 1100.0
    assert cost.latency_p95_ms == 4000.0


def test_line_item_f1_without_predictions() -> None:
    truth = CLEAN[0]

    metrics = score_model([truth], {})

    assert metrics.line_items.precision.value is None
    assert metrics.line_items.recall.value == 0.0
    assert metrics.line_items.f1 is None
