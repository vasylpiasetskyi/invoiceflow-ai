"""`evals.run --checks`: the business checks scored on hand-made predictions."""

import json
from decimal import Decimal
from pathlib import Path
from typing import Any

from evals.check_scoring import REFERENCE_DATES, ChecksSetup
from evals.dataset.build import DATASETS
from evals.dataset.models import DocumentTruth, ProblemKind
from evals.predictions import Prediction
from evals.run import load_truths, write_report
from invoiceflow.checks import CHECKS_VERSION, CheckSettings

TRUTHS = load_truths(DATASETS / "v1")
COMMIT = "c" * 40


def with_problem(kind: ProblemKind) -> list[DocumentTruth]:
    return [t for t in TRUTHS if any(p.kind is kind for p in t.problems)]


CLEAN = [t for t in TRUTHS if not t.problems]
WRONG_TOTALS = with_problem(ProblemKind.WRONG_TOTAL)
PO_MISMATCHES = with_problem(ProblemKind.PO_MISMATCH)


def prediction(truth: DocumentTruth, **invoice_changes: Any) -> Prediction:
    return Prediction(
        doc_id=truth.doc_id,
        model="model-x",
        prompt_version="p1",
        invoice=truth.invoice.model_copy(update=invoice_changes),
    )


def report(tmp_path: Path, predictions: list[Prediction]) -> tuple[dict[str, Any], str]:
    path = tmp_path / "x.jsonl"
    path.write_text("".join(p.model_dump_json() + "\n" for p in predictions))
    markdown_path, json_path = write_report(
        dataset="v1",
        predictions_paths=[path],
        out_dir=tmp_path / "reports",
        git_commit=COMMIT,
        today="2026-12-19",
        checks=True,
    )
    return json.loads(json_path.read_text()), markdown_path.read_text()


def scores(data: dict[str, Any], kind: ProblemKind) -> tuple[float, float]:
    [run] = data["runs"]
    check = run["metrics"]["checks"][kind.value]
    return check["precision"]["value"], check["recall"]["value"]


def test_perfect_extraction_gives_perfect_checks(tmp_path: Path) -> None:
    data, markdown = report(tmp_path, [prediction(t) for t in TRUTHS])

    checks = data["business_checks"]
    assert (
        checks["setup"]
        == ChecksSetup(CHECKS_VERSION, REFERENCE_DATES["v1"], CheckSettings()).to_dict()
    )
    for kind in ProblemKind:
        assert scores(data, kind) == (1.0, 1.0)
        truth = checks["ground_truth"][kind.value]
        assert (truth["precision"]["value"], truth["recall"]["value"]) == (1.0, 1.0)
    assert checks["flags"] == {"ground truth": [], "model-x (prompt p1)": []}
    assert checks["date_sanity_false_alarms"] == {"ground truth": 0, "model-x (prompt p1)": 0}
    assert "| Metric | ground truth | model-x (prompt p1) |" in markdown
    assert "Reference date for the date checks: 2026-07-01" in markdown
    assert "**ground truth**: none" in markdown
    assert "**model-x (prompt p1)**: none" in markdown


def test_extraction_errors_become_check_misses_and_false_alarms(tmp_path: Path) -> None:
    """Hand count: the model reads one wrong total as the right one (a miss) and misreads
    one clean total (a false alarm); one PO-mismatch document fails extraction (a miss).
    wrong_total: 7 of 8 injected caught, 7 of 8 flags right; po_mismatch: 7 of 8 caught."""
    fixed, misread = WRONG_TOTALS[0], CLEAN[0]
    failed = PO_MISMATCHES[0]
    predictions = []
    for truth in TRUTHS:
        if truth is fixed:
            # Totals made consistent: the lines' sum as subtotal, plus the printed tax.
            tax = truth.invoice.tax
            assert tax is not None
            line_sum = sum(line.amount or Decimal(0) for line in truth.invoice.line_items)
            predictions.append(prediction(truth, subtotal=line_sum, tax=tax, total=line_sum + tax))
        elif truth is misread:
            assert truth.invoice.total is not None
            predictions.append(prediction(truth, total=truth.invoice.total + 100))
        elif truth is failed:
            predictions.append(prediction(truth).model_copy(update={"invoice": None}))
        else:
            predictions.append(prediction(truth))

    data, markdown = report(tmp_path, predictions)

    assert scores(data, ProblemKind.WRONG_TOTAL) == (7 / 8, 7 / 8)
    assert scores(data, ProblemKind.PO_MISMATCH) == (1.0, 7 / 8)
    flags = data["business_checks"]["flags"]["model-x (prompt p1)"]
    assert {(f["doc_id"], f["kind"], f["problem"]) for f in flags} == {
        (fixed.doc_id, "missed", "wrong_total"),
        (misread.doc_id, "false alarm", "wrong_total"),
        (failed.doc_id, "missed", "po_mismatch"),
    }
    assert f"- `{misread.doc_id}` false alarm, wrong_total: total " in markdown
    assert "**ground truth**: none" in markdown
    assert "**model-x (prompt p1)**: 3" in markdown


def test_a_duplicate_is_missed_when_its_original_failed_extraction(tmp_path: Path) -> None:
    [duplicate, *_] = with_problem(ProblemKind.DUPLICATE)
    original_id = duplicate.problems[0].detail.rsplit(" ", 1)[-1]
    predictions = [
        prediction(t).model_copy(update={"invoice": None})
        if t.doc_id == original_id
        else prediction(t)
        for t in TRUTHS
    ]

    data, _ = report(tmp_path, predictions)

    flags = data["business_checks"]["flags"]["model-x (prompt p1)"]
    assert {(f["doc_id"], f["kind"], f["problem"]) for f in flags} == {
        (duplicate.doc_id, "missed", "duplicate")
    }


def test_without_the_flag_the_report_has_no_checks(tmp_path: Path) -> None:
    path = tmp_path / "x.jsonl"
    path.write_text(prediction(TRUTHS[0]).model_dump_json() + "\n")

    markdown_path, json_path = write_report(
        dataset="v1",
        predictions_paths=[path],
        out_dir=tmp_path,
        git_commit=COMMIT,
        today="2026-12-19",
    )

    assert json.loads(json_path.read_text())["business_checks"] is None
    assert "Not available: these predictions have no check results." in markdown_path.read_text()
