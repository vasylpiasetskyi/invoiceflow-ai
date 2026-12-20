"""`evals.run --routing`: the review routing scored on hand-made predictions.

The expected numbers are counted from the dataset itself: a document goes to review when
it has an injected problem (each makes exactly one check fail, see test_checks.py) or is
the first of its supplier in dataset order.
"""

import json
from datetime import timedelta
from pathlib import Path
from typing import Any

from evals.dataset.build import DATASETS
from evals.dataset.models import DocumentTruth
from evals.predictions import Prediction
from evals.run import load_truths, write_report

TRUTHS = load_truths(DATASETS / "v1")
MODEL = "model-x (prompt p1)"


def first_of_each_supplier() -> set[str]:
    seen: set[str | None] = set()
    first: set[str] = set()
    for truth in TRUTHS:
        if truth.invoice.supplier_name not in seen:
            seen.add(truth.invoice.supplier_name)
            first.add(truth.doc_id)
    return first


FIRST = first_of_each_supplier()
TO_REVIEW = FIRST | {t.doc_id for t in TRUTHS if t.problems}
# Originals of the injected duplicates: a later document depends on them being read.
ORIGINALS = {
    p.detail.rsplit(" ", 1)[-1] for t in TRUTHS for p in t.problems if p.kind.value == "duplicate"
}
# Clean documents whose supplier was seen before, that no duplicate refers to:
# auto-approved when read right, and nothing else changes when they are read wrong.
PLAIN = [t for t in TRUTHS if t.doc_id not in TO_REVIEW | ORIGINALS]


def prediction(truth: DocumentTruth, **changes: Any) -> Prediction:
    return Prediction(
        doc_id=truth.doc_id, model="model-x", prompt_version="p1", invoice=truth.invoice
    ).model_copy(update=changes)


def report(
    tmp_path: Path, predictions: list[Prediction], *, routing: bool = True
) -> tuple[dict[str, Any], str]:
    path = tmp_path / "x.jsonl"
    path.write_text("".join(p.model_dump_json() + "\n" for p in predictions))
    markdown_path, json_path = write_report(
        dataset="v1",
        predictions_paths=[path],
        out_dir=tmp_path / "reports",
        git_commit="c" * 40,
        today="2026-12-20",
        routing=routing,
    )
    return json.loads(json_path.read_text()), markdown_path.read_text()


def routing_of(data: dict[str, Any]) -> dict[str, Any]:
    [run] = data["runs"]
    return dict(run["metrics"]["routing"])


def counts(ratio: dict[str, Any]) -> tuple[int, int]:
    return ratio["successes"], ratio["total"]


def test_the_dataset_has_what_the_hand_count_needs() -> None:
    assert (len(TRUTHS), len(FIRST)) == (150, 12)
    assert len(ORIGINALS) == 7
    assert len(PLAIN) >= 3


def test_perfect_extraction_routes_like_the_ground_truth(tmp_path: Path) -> None:
    data, markdown = report(tmp_path, [prediction(t) for t in TRUTHS])

    auto = 150 - len(TO_REVIEW)
    routing = routing_of(data)
    assert counts(routing["auto_approved"]) == (auto, 150)
    assert counts(routing["wrong_caught"]) == (0, 0)  # nothing was read wrong
    section = data["business_checks"]["routing"]
    assert section["version"] == "routing-v1"
    assert counts(section["ground_truth"]["auto_approved"]) == (auto, 150)
    assert section["injected_problems"] == 30
    assert section["injected_problems_auto_approved"] == {"ground truth": [], MODEL: []}
    reasons = section["reasons"][MODEL]
    assert reasons["new_supplier"] == 12
    assert reasons == section["reasons"]["ground truth"]
    assert "## Routing" in markdown
    assert "| Injected problems auto-approved | 0 of 30 | 0 of 30 |" in markdown


def test_a_misread_caught_by_a_check_and_one_no_check_sees(tmp_path: Path) -> None:
    """The buyer's VAT number as the supplier's tax ID fails `po_match`: caught. A due
    date one day off is still a valid date: nothing fails, it is auto-approved wrong."""
    caught, unseen = PLAIN[0], PLAIN[1]
    due = unseen.invoice.due_date
    assert due is not None
    predictions = [
        prediction(t, invoice=t.invoice.model_copy(update={"supplier_tax_id": "GB418229057"}))
        if t is caught
        else prediction(t, invoice=t.invoice.model_copy(update={"due_date": due + timedelta(1)}))
        if t is unseen
        else prediction(t)
        for t in TRUTHS
    ]

    data, _ = report(tmp_path, predictions)

    auto = 150 - len(TO_REVIEW) - 1  # `caught` went to review
    routing = routing_of(data)
    assert counts(routing["auto_approved"]) == (auto, 150)
    assert counts(routing["wrong_caught"]) == (1, 2)
    assert counts(routing["auto_approved_wrong"]) == (1, auto)
    reasons = data["business_checks"]["routing"]["reasons"]
    assert reasons[MODEL]["check_failed: po_match"] == (
        reasons["ground truth"]["check_failed: po_match"] + 1
    )


def test_an_invalid_answer_goes_to_review_and_a_failed_call_fails(tmp_path: Path) -> None:
    invalid, failed = PLAIN[0], PLAIN[1]
    predictions = [
        prediction(t, invoice=None, error="invalid", validation_problems=["total: not a number"])
        if t is invalid
        else prediction(t, invoice=None, error="LLMUnavailableError: server down")
        if t is failed
        else prediction(t)
        for t in TRUTHS
    ]

    data, _ = report(tmp_path, predictions)

    routing = routing_of(data)
    assert counts(routing["auto_approved"]) == (150 - len(TO_REVIEW) - 2, 150)
    assert counts(routing["wrong_caught"]) == (2, 2)  # neither is auto-approved
    assert data["business_checks"]["routing"]["reasons"][MODEL]["extraction_invalid"] == 1


def test_an_injected_problem_the_model_hides_is_auto_approved_and_listed(
    tmp_path: Path,
) -> None:
    """A wrong total read as the right one: the check cannot see it."""
    [hidden] = [
        t
        for t in TRUTHS
        if t.doc_id not in FIRST
        and [p.kind.value for p in t.problems] == ["wrong_total"]
        and "total" in t.problems[0].detail
    ][:1]
    subtotal, tax = hidden.invoice.subtotal, hidden.invoice.tax
    assert subtotal is not None
    assert tax is not None
    fixed = hidden.invoice.model_copy(update={"total": subtotal + tax})
    predictions = [prediction(t, invoice=fixed) if t is hidden else prediction(t) for t in TRUTHS]

    data, markdown = report(tmp_path, predictions)

    section = data["business_checks"]["routing"]
    assert section["injected_problems_auto_approved"][MODEL] == [hidden.doc_id]
    assert f"- **{MODEL}**: `{hidden.doc_id}`" in markdown


def test_without_the_flag_there_is_no_routing(tmp_path: Path) -> None:
    data, markdown = report(tmp_path, [prediction(t) for t in TRUTHS[:3]], routing=False)

    [run] = data["runs"]
    assert run["metrics"]["routing"] is None
    assert data["business_checks"] is None
    assert "## Routing" not in markdown
