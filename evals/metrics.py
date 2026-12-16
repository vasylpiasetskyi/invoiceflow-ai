"""Quality metrics for one model's predictions against ground truth. Pure functions.

The rules that decide the numbers are in `SCORING_RULES`; every report repeats them.
"""

import math
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from evals.dataset.models import DocumentTruth, ProblemKind
from evals.predictions import Prediction
from invoiceflow.extraction.normalize import normalize_id, normalize_name, round_money
from invoiceflow.extraction.schema import Invoice, LineItem

Z_95 = 1.959963984540054

SCORING_RULES: tuple[str, ...] = (
    "A document without a prediction, or with a failed extraction, is wrong on every field "
    "and line item. It is never skipped.",
    "A field that is not on the document is correct only if the prediction also leaves it "
    "empty. A value for a missing field counts as wrong.",
    "Exact match compares typed values (1234.5 equals 1234.50; text as is). Normalized match "
    "ignores case and punctuation in names, separators in IDs, and rounds money to cents.",
    "Line items: each predicted row pairs one-to-one with the first unpaired truth row that "
    "has the same normalized description. A pair is correct when quantity, unit price and "
    "amount also match. Precision and recall are summed over all rows.",
    "A document is fully correct when every header field matches (normalized) and its line "
    "items match exactly, with no missing or extra rows.",
    "Checks: a problem type is flagged per document; precision and recall per type.",
    "Routing: a document without a route counts as failed (never auto-approved). A wrong "
    "extraction is caught when it is not auto-approved.",
    "Intervals are Wilson 95%. Latency percentiles are nearest-rank. 'n/a' means the "
    "predictions do not include that data; it is never shown as 0.",
)

FIELDS: tuple[str, ...] = tuple(name for name in Invoice.model_fields if name != "line_items")


def _same(value: Any) -> Any:
    return value


_NORMALIZERS: dict[str, Callable[[Any], Any]] = {
    "supplier_name": normalize_name,
    "supplier_tax_id": normalize_id,
    "invoice_number": normalize_id,
    "po_number": normalize_id,
    "subtotal": round_money,
    "tax": round_money,
    "total": round_money,
}


@dataclass(frozen=True)
class Ratio:
    """`successes` out of `total`, with a Wilson 95% interval."""

    successes: int
    total: int

    @property
    def value(self) -> float | None:
        return self.successes / self.total if self.total else None

    @property
    def interval(self) -> tuple[float, float] | None:
        return wilson_interval(self.successes, self.total)


def wilson_interval(successes: int, total: int, z: float = Z_95) -> tuple[float, float] | None:
    """Wilson score interval for a proportion. Sound for small samples and for 0% or 100%."""
    if total == 0:
        return None
    if not 0 <= successes <= total:
        raise ValueError("successes must be between 0 and total")
    p = successes / total
    denominator = 1 + z**2 / total
    centre = (p + z**2 / (2 * total)) / denominator
    margin = z * math.sqrt(p * (1 - p) / total + z**2 / (4 * total**2)) / denominator
    return max(0.0, centre - margin), min(1.0, centre + margin)


def percentile(values: Sequence[float], p: float) -> float | None:
    """Nearest-rank percentile: always one of the observed values."""
    if not values:
        return None
    ordered = sorted(values)
    rank = max(1, math.ceil(p / 100 * len(ordered)))
    return ordered[rank - 1]


def field_matches(name: str, truth: Any, predicted: Any) -> tuple[bool, bool]:
    """(exact, normalized) match of one field value."""
    if truth is None or predicted is None:
        both_missing = truth is None and predicted is None
        return both_missing, both_missing
    normalize = _NORMALIZERS.get(name, _same)
    return truth == predicted, normalize(truth) == normalize(predicted)


def row_matches(truth: LineItem, predicted: LineItem) -> bool:
    """Quantity, unit price and amount of a paired row are all right."""

    def money(value: Decimal | None) -> Decimal | None:
        return None if value is None else round_money(value)

    return (
        truth.quantity == predicted.quantity
        and money(truth.unit_price) == money(predicted.unit_price)
        and money(truth.amount) == money(predicted.amount)
    )


@dataclass(frozen=True)
class RowPairing:
    pairs: list[tuple[LineItem, LineItem]]  # (truth row, predicted row)
    missing: list[LineItem]  # truth rows no prediction paired with
    extra: list[LineItem]  # predicted rows with no truth row


def pair_line_items(truth: Sequence[LineItem], predicted: Sequence[LineItem]) -> RowPairing:
    """Pair each predicted row with the first unpaired truth row of the same description."""
    unpaired = list(truth)
    pairs: list[tuple[LineItem, LineItem]] = []
    extra: list[LineItem] = []
    for row in predicted:
        key = normalize_name(row.description)
        for index, candidate in enumerate(unpaired):
            if normalize_name(candidate.description) == key:
                pairs.append((unpaired.pop(index), row))
                break
        else:
            extra.append(row)
    return RowPairing(pairs, unpaired, extra)


def correct_line_items(truth: Sequence[LineItem], predicted: Sequence[LineItem]) -> int:
    """Number of predicted rows that pair with a truth row and match it fully."""
    return sum(row_matches(t, p) for t, p in pair_line_items(truth, predicted).pairs)


@dataclass(frozen=True)
class FieldScore:
    field: str
    exact: Ratio
    normalized: Ratio


@dataclass(frozen=True)
class LineItemScore:
    correct: int
    predicted: int
    truth: int

    @property
    def precision(self) -> Ratio:
        return Ratio(self.correct, self.predicted)

    @property
    def recall(self) -> Ratio:
        return Ratio(self.correct, self.truth)

    @property
    def f1(self) -> float | None:
        precision, recall = self.precision.value, self.recall.value
        if precision is None or recall is None:
            return None
        if precision + recall == 0:
            return 0.0
        return 2 * precision * recall / (precision + recall)


@dataclass(frozen=True)
class CheckScore:
    kind: ProblemKind
    precision: Ratio
    recall: Ratio


@dataclass(frozen=True)
class RoutingScore:
    auto_approved: Ratio
    wrong_caught: Ratio  # wrong extractions sent to review or failed
    auto_approved_wrong: Ratio  # auto-approved documents with a wrong extraction


@dataclass(frozen=True)
class CostLatency:
    documents_with_cost: int
    total_cost_usd: Decimal | None
    mean_cost_usd: Decimal | None
    latency_p50_ms: float | None
    latency_p95_ms: float | None


@dataclass(frozen=True)
class ModelMetrics:
    documents: int
    failed_extractions: int
    fields: list[FieldScore]
    line_items: LineItemScore
    header_all_correct: Ratio  # every header field right (normalized)
    document_all_correct: Ratio  # every header field and every line item right
    checks: list[CheckScore] | None
    routing: RoutingScore | None
    cost_latency: CostLatency


def score_model(
    truths: Sequence[DocumentTruth], predictions: dict[str, Prediction]
) -> ModelMetrics:
    """Score one model's predictions (by doc_id) against every truth document."""
    rows = [(truth, predictions.get(truth.doc_id)) for truth in truths]
    n = len(rows)

    exact = dict.fromkeys(FIELDS, 0)
    normalized = dict.fromkeys(FIELDS, 0)
    lines_correct = lines_predicted = lines_truth = 0
    header_correct = document_correct = failed = 0
    document_ok: dict[str, bool] = {}

    for truth, prediction in rows:
        invoice = prediction.invoice if prediction else None
        truth_lines = truth.invoice.line_items
        lines_truth += len(truth_lines)
        if invoice is None:
            failed += 1
            document_ok[truth.doc_id] = False
            continue
        header_ok = True
        for name in FIELDS:
            is_exact, is_normalized = field_matches(
                name, getattr(truth.invoice, name), getattr(invoice, name)
            )
            exact[name] += is_exact
            normalized[name] += is_normalized
            header_ok &= is_normalized
        correct = correct_line_items(truth_lines, invoice.line_items)
        lines_correct += correct
        lines_predicted += len(invoice.line_items)
        lines_ok = correct == len(truth_lines) == len(invoice.line_items)
        header_correct += header_ok
        document_correct += header_ok and lines_ok
        document_ok[truth.doc_id] = header_ok and lines_ok

    present = [prediction for _, prediction in rows if prediction is not None]
    return ModelMetrics(
        documents=n,
        failed_extractions=failed,
        fields=[
            FieldScore(name, Ratio(exact[name], n), Ratio(normalized[name], n)) for name in FIELDS
        ],
        line_items=LineItemScore(lines_correct, lines_predicted, lines_truth),
        header_all_correct=Ratio(header_correct, n),
        document_all_correct=Ratio(document_correct, n),
        checks=_score_checks(rows) if any(p.problems is not None for p in present) else None,
        routing=(
            _score_routing(rows, document_ok) if any(p.route is not None for p in present) else None
        ),
        cost_latency=_score_cost_latency(present),
    )


def _score_checks(rows: list[tuple[DocumentTruth, Prediction | None]]) -> list[CheckScore]:
    """Per problem kind. A document whose prediction has no problem list flags nothing."""
    scores = []
    for kind in ProblemKind:
        true_positive = flagged = actual = 0
        for truth, prediction in rows:
            is_actual = any(problem.kind is kind for problem in truth.problems)
            is_flagged = bool(prediction and prediction.problems and kind in prediction.problems)
            actual += is_actual
            flagged += is_flagged
            true_positive += is_actual and is_flagged
        scores.append(CheckScore(kind, Ratio(true_positive, flagged), Ratio(true_positive, actual)))
    return scores


def _score_routing(
    rows: list[tuple[DocumentTruth, Prediction | None]], document_ok: dict[str, bool]
) -> RoutingScore:
    """A document without a route never reached approval; it counts as failed."""
    auto = wrong = wrong_caught = auto_wrong = 0
    for truth, prediction in rows:
        route = (prediction.route if prediction else None) or "failed"
        is_wrong = not document_ok[truth.doc_id]
        auto += route == "auto_approved"
        wrong += is_wrong
        wrong_caught += is_wrong and route != "auto_approved"
        auto_wrong += is_wrong and route == "auto_approved"
    return RoutingScore(
        auto_approved=Ratio(auto, len(rows)),
        wrong_caught=Ratio(wrong_caught, wrong),
        auto_approved_wrong=Ratio(auto_wrong, auto),
    )


def _score_cost_latency(predictions: list[Prediction]) -> CostLatency:
    costs = [p.cost_usd for p in predictions if p.cost_usd is not None]
    latencies = [p.latency_ms for p in predictions if p.latency_ms is not None]
    total = sum(costs, Decimal(0)) if costs else None
    return CostLatency(
        documents_with_cost=len(costs),
        total_cost_usd=total,
        mean_cost_usd=total / len(costs) if total is not None else None,
        latency_p50_ms=percentile(latencies, 50),
        latency_p95_ms=percentile(latencies, 95),
    )
