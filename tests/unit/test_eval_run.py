"""The M1 "done when": evals.run on perfect and deliberately broken predictions."""

import json
import subprocess
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from evals.dataset.build import DATASETS
from evals.dataset.models import DocumentTruth
from evals.predictions import Prediction
from evals.run import (
    PredictionsError,
    git_describe,
    load_truths,
    main,
    report_name,
    write_report,
)

TRUTHS = load_truths(DATASETS / "v1")
COMMIT = "a" * 40
TODAY = "2026-12-15"


def write_jsonl(path: Path, predictions: list[Prediction]) -> Path:
    path.write_text("".join(p.model_dump_json() + "\n" for p in predictions))
    return path


def perfect(truth: DocumentTruth, model: str = "model-a") -> Prediction:
    return Prediction(
        doc_id=truth.doc_id,
        model=model,
        prompt_version="p1",
        invoice=truth.invoice,
        problems=[problem.kind for problem in truth.problems],
        route="needs_review" if truth.problems else "auto_approved",
        cost_usd=Decimal(0),
        latency_ms=1000.0,
    )


def broken(index: int, truth: DocumentTruth) -> Prediction | None:
    """Model B: every 15th document fails, every 10th has a wrong total, the last is missing.

    Hand count over 150 documents (indexes 0-149):
    - failed: indexes divisible by 15 -> 10 documents, plus the missing one -> 11.
    - wrong total only: divisible by 10 but not by 15 -> 10 documents.
    - so the total is right on 150 - 11 - 10 = 129, every other field on 139.
    - routed to review: indexes divisible by 10 -> 15; the missing one counts as failed.
    - wrong documents: 21; caught: 15 + 1 = 16; auto-approved: 150 - 15 - 1 = 134,
      of which wrong: failed but not divisible by 10 -> 15, 45, 75, 105, 135 -> 5.
    """
    if index == 149:
        return None
    invoice = truth.invoice
    if index % 10 == 0:
        invoice = invoice.model_copy(update={"total": Decimal("1.00")})
    return Prediction(
        doc_id=truth.doc_id,
        model="model-b",
        prompt_version="p1",
        invoice=None if index % 15 == 0 else invoice,
        route="needs_review" if index % 10 == 0 else "auto_approved",
        cost_usd=Decimal("0.0021"),
        latency_ms=2000.0 + 10 * index,
    )


def run(tmp_path: Path, predictions: list[Prediction], **kwargs: Any) -> dict[str, Any]:
    path = write_jsonl(tmp_path / "predictions.jsonl", predictions)
    _, json_path = write_report(
        dataset="v1",
        predictions_paths=[path],
        out_dir=tmp_path / "reports",
        git_commit=COMMIT,
        today=TODAY,
        **kwargs,
    )
    report: dict[str, Any] = json.loads(json_path.read_text())
    return report


def runs_by_model(report: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {entry["model"]: entry["metrics"] for entry in report["runs"]}


def value(ratio: dict[str, Any]) -> tuple[int, int]:
    return ratio["successes"], ratio["total"]


def test_perfect_predictions_give_100_percent(tmp_path: Path) -> None:
    metrics = runs_by_model(run(tmp_path, [perfect(t) for t in TRUTHS]))["model-a"]

    assert metrics["documents"] == 150
    assert metrics["failed_extractions"] == 0
    assert value(metrics["document_all_correct"]) == (150, 150)
    for field, scores in metrics["fields"].items():
        assert value(scores["exact"]) == (150, 150), field
        assert value(scores["normalized"]) == (150, 150), field
    assert metrics["line_items"]["f1"] == 1.0
    for kind, scores in metrics["checks"].items():
        assert scores["precision"]["value"] == 1.0, kind
        assert scores["recall"]["value"] == 1.0, kind
    assert value(metrics["routing"]["wrong_caught"]) == (0, 0)  # nothing to catch
    assert metrics["routing"]["wrong_caught"]["value"] is None
    assert value(metrics["routing"]["auto_approved_wrong"]) == (0, 120)
    assert metrics["cost_latency"]["mean_cost_usd"] == "0"


def test_broken_predictions_give_hand_computed_numbers(tmp_path: Path) -> None:
    predictions = [p for i, t in enumerate(TRUTHS) if (p := broken(i, t))]

    metrics = runs_by_model(run(tmp_path, predictions))["model-b"]

    assert metrics["failed_extractions"] == 11
    assert value(metrics["fields"]["total"]["normalized"]) == (129, 150)
    for field in set(metrics["fields"]) - {"total"}:
        assert value(metrics["fields"][field]["normalized"]) == (139, 150), field
    assert value(metrics["document_all_correct"]) == (129, 150)
    routing = metrics["routing"]
    assert value(routing["wrong_caught"]) == (16, 21)
    assert value(routing["auto_approved"]) == (134, 150)
    assert value(routing["auto_approved_wrong"]) == (5, 134)
    assert metrics["checks"] is None
    cost = metrics["cost_latency"]
    assert cost["documents_with_cost"] == 149
    assert cost["total_cost_usd"] == "0.3129"
    assert cost["latency_p50_ms"] == 2740.0  # nearest rank 75 of 149: index 74
    assert cost["latency_p95_ms"] == 3410.0  # nearest rank 142 of 149: index 141


def test_two_models_side_by_side(tmp_path: Path) -> None:
    predictions = [perfect(t) for t in TRUTHS]
    predictions += [p for i, t in enumerate(TRUTHS) if (p := broken(i, t))]
    path = write_jsonl(tmp_path / "both.jsonl", predictions)

    markdown_path, json_path = write_report(
        dataset="v1",
        predictions_paths=[path],
        out_dir=tmp_path,
        hardware="8-core CPU, 32 GB RAM",
        git_commit=COMMIT,
        today=TODAY,
    )

    report = json.loads(json_path.read_text())
    assert [entry["model"] for entry in report["runs"]] == ["model-a", "model-b"]
    markdown = markdown_path.read_text()
    assert "| Metric | model-a (prompt p1) | model-b (prompt p1) |" in markdown
    assert "| All fields and line items correct | 100.0% (97.5-100.0) | 86.0% (79.5-90.7) |" in (
        markdown
    )
    # Model A had nothing wrong to catch: n/a, not 0% or 100%.
    assert "| Wrong extractions sent to review | n/a | 76.2% (54.9-89.4) |" in markdown
    assert "| Auto-approved but wrong | 0.0% (0.0-3.1) | 3.7% (1.6-8.4) |" in markdown
    assert "8-core CPU, 32 GB RAM" in markdown
    assert markdown_path.name == "2026-12-15-v1-model-a-vs-model-b.md"


def test_report_header_names_what_was_measured(tmp_path: Path) -> None:
    report = run(tmp_path, [perfect(t) for t in TRUTHS])

    assert report["date"] == TODAY
    assert report["git_commit"] == COMMIT
    assert report["dataset"]["version"] == "v1"
    assert report["dataset"]["synthetic"] is True
    assert report["dataset"]["documents"] == 150
    assert len(report["predictions"][0]["sha256"]) == 64
    assert report["scoring_rules"]
    markdown = (tmp_path / "reports" / "2026-12-15-v1-model-a.md").read_text()
    assert "**synthetic**" in markdown
    assert "## How it is scored" in markdown


def test_missing_documents_count_as_failures(tmp_path: Path) -> None:
    metrics = runs_by_model(run(tmp_path, [perfect(t) for t in TRUTHS[:100]]))["model-a"]

    assert metrics["documents"] == 150
    assert metrics["failed_extractions"] == 50
    assert value(metrics["document_all_correct"]) == (100, 150)


def test_checks_section_without_check_results(tmp_path: Path) -> None:
    prediction = perfect(TRUTHS[0]).model_copy(update={"problems": None})
    run(tmp_path, [prediction])

    markdown = (tmp_path / "reports" / "2026-12-15-v1-model-a.md").read_text()
    assert "Not available: these predictions have no check results." in markdown


def test_invalid_line_names_its_line_number(tmp_path: Path) -> None:
    path = write_jsonl(tmp_path / "p.jsonl", [perfect(TRUTHS[0])])
    path.write_text(path.read_text() + '{"doc_id": "inv-0002"}\n')

    with pytest.raises(PredictionsError, match="line 2"):
        write_report(dataset="v1", predictions_paths=[path], out_dir=tmp_path, git_commit=COMMIT)


def test_unknown_document_is_an_error(tmp_path: Path) -> None:
    prediction = perfect(TRUTHS[0]).model_copy(update={"doc_id": "inv-9999"})
    path = write_jsonl(tmp_path / "p.jsonl", [prediction])

    with pytest.raises(PredictionsError, match="unknown doc_id inv-9999"):
        write_report(dataset="v1", predictions_paths=[path], out_dir=tmp_path, git_commit=COMMIT)


def test_second_prediction_for_a_document_is_an_error(tmp_path: Path) -> None:
    path = write_jsonl(tmp_path / "p.jsonl", [perfect(TRUTHS[0]), perfect(TRUTHS[0])])

    with pytest.raises(PredictionsError, match="second prediction for inv-0001"):
        write_report(dataset="v1", predictions_paths=[path], out_dir=tmp_path, git_commit=COMMIT)


def test_same_document_by_two_prompt_versions_is_fine(tmp_path: Path) -> None:
    second = perfect(TRUTHS[0]).model_copy(update={"prompt_version": "p2"})
    report = run(tmp_path, [perfect(TRUTHS[0]), second])

    assert [entry["prompt_version"] for entry in report["runs"]] == ["p1", "p2"]


def test_empty_predictions_file_is_an_error(tmp_path: Path) -> None:
    path = tmp_path / "p.jsonl"
    path.write_text("\n")

    with pytest.raises(PredictionsError, match="no predictions"):
        write_report(dataset="v1", predictions_paths=[path], out_dir=tmp_path, git_commit=COMMIT)


def test_tampered_dataset_is_refused(tmp_path: Path) -> None:
    copy = tmp_path / "datasets" / "v1"
    for path in (DATASETS / "v1").rglob("*"):
        if path.is_file():
            target = copy / path.relative_to(DATASETS / "v1")
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(path.read_bytes())
    (copy / "documents" / "inv-0001.json").write_text("{}")
    predictions = write_jsonl(tmp_path / "p.jsonl", [perfect(TRUTHS[0])])

    with pytest.raises(PredictionsError, match="does not match its manifest"):
        write_report(
            dataset="v1",
            predictions_paths=[predictions],
            out_dir=tmp_path,
            datasets=tmp_path / "datasets",
            git_commit=COMMIT,
        )


def test_reports_are_never_overwritten(tmp_path: Path) -> None:
    run(tmp_path, [perfect(TRUTHS[0])])

    with pytest.raises(FileExistsError, match="never overwritten"):
        run(tmp_path, [perfect(TRUTHS[0])])


def test_report_name_is_safe() -> None:
    assert report_name("2026-12-15", "v1", []) == "2026-12-15-v1"


def test_cli_writes_a_report(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    predictions = write_jsonl(tmp_path / "p.jsonl", [perfect(t, "qwen3.5:9b") for t in TRUTHS])

    code = main(
        ["--dataset", "v1", "--predictions", str(predictions), "--out", str(tmp_path / "out")]
    )

    assert code == 0
    assert "wrote" in capsys.readouterr().out
    (markdown,) = (tmp_path / "out").glob("*-v1-qwen3.5-9b.md")
    assert "qwen3.5:9b (prompt p1)" in markdown.read_text()


def test_cli_reports_errors_without_a_traceback(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "p.jsonl"
    path.write_text("not json\n")

    with pytest.raises(SystemExit) as exit_info:
        main(["--dataset", "v1", "--predictions", str(path), "--out", str(tmp_path)])

    assert exit_info.value.code == 2
    assert "line 1" in capsys.readouterr().err


def test_run_and_report_outputs_do_not_make_the_tree_dirty(tmp_path: Path) -> None:
    def git(*args: str) -> None:
        subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True)  # noqa: S603, S607

    git("init", "-q")
    git("config", "user.email", "test@example.invalid")
    git("config", "user.name", "Test")
    (tmp_path / "code.py").write_text("x = 1\n")
    git("add", "code.py")
    git("commit", "-q", "-m", "init")
    for folder in ("evals/runs", "evals/reports"):
        (tmp_path / folder).mkdir(parents=True)
        (tmp_path / folder / "new.jsonl").write_text("{}\n")

    assert not git_describe(tmp_path).endswith("-dirty")

    (tmp_path / "code.py").write_text("x = 2\n")
    assert git_describe(tmp_path).endswith("-dirty")


def write_meta(predictions: Path, model: str, hardware: str, commit: str = "b" * 40) -> None:
    meta = {
        "settings": {
            "dataset": "v1",
            "documents": 150,
            "model": model,
            "prompt_version": "p1",
            "provider": "openai_compatible",
            "temperature": 0.0,
            "reasoning_effort": "none",
            "max_output_tokens": 4096,
        },
        "hardware": hardware,
        "git_commits": [commit],
        "server_context_lengths": [8192],
        "started_at": "2026-12-16T16:00:00+00:00",
        "finished_at": "2026-12-16T17:00:00+00:00",
    }
    predictions.with_suffix(".meta.json").write_text(json.dumps(meta))


def test_several_files_with_run_details_and_findings(tmp_path: Path) -> None:
    file_a = write_jsonl(tmp_path / "a.jsonl", [perfect(t) for t in TRUTHS])
    file_b = write_jsonl(
        tmp_path / "b.jsonl", [p for i, t in enumerate(TRUTHS) if (p := broken(i, t))]
    )
    write_meta(file_a, "model-a", "test GPU, test CPU")
    write_meta(file_b, "model-b", "test GPU, test CPU", commit="c" * 40 + "-dirty")

    markdown_path, json_path = write_report(
        dataset="v1",
        predictions_paths=[file_a, file_b],
        out_dir=tmp_path / "reports",
        notes="Model B fails every 15th document.\n",
        git_commit=COMMIT,
        today=TODAY,
    )

    report = json.loads(json_path.read_text())
    assert report["report_format_version"] == 3
    assert report["business_checks"] is None  # not asked for
    assert [item["file"] for item in report["predictions"]] == ["a.jsonl", "b.jsonl"]
    assert report["predictions"][1]["run"]["settings"]["model"] == "model-b"
    assert report["hardware"] == "test GPU, test CPU"  # named once for both files
    markdown = markdown_path.read_text()
    assert "- Predictions: `a.jsonl`" in markdown
    assert "- Predictions: `b.jsonl`" in markdown
    assert "## Findings (written by hand)\n\nModel B fails every 15th document.\n" in markdown
    assert "| `a.jsonl` | model-a | p1 | 0.0 | none | 4096 | 8192 | `bbbbbbb` |" in markdown
    assert "`ccccccc-dirty`" in markdown
    assert "## Error analysis" in markdown
    assert "### model-b (prompt p1)" in markdown
    assert "#### Worst 10 documents" in markdown
    # The findings come right after the summary, before the details.
    assert markdown.index("## Findings") < markdown.index("## Run settings")
    assert markdown.index("## Error analysis") < markdown.index("## How it is scored")


def test_a_document_predicted_in_two_files_is_an_error(tmp_path: Path) -> None:
    first = write_jsonl(tmp_path / "first.jsonl", [perfect(TRUTHS[0])])
    second = write_jsonl(tmp_path / "second.jsonl", [perfect(TRUTHS[0])])

    with pytest.raises(PredictionsError, match=r"the first is in first\.jsonl line 1"):
        write_report(
            dataset="v1", predictions_paths=[first, second], out_dir=tmp_path, git_commit=COMMIT
        )


def test_hand_made_predictions_have_no_run_settings(tmp_path: Path) -> None:
    run(tmp_path, [perfect(t) for t in TRUTHS])

    markdown = (tmp_path / "reports" / "2026-12-15-v1-model-a.md").read_text()
    assert "## Run settings" not in markdown
    assert "## Findings" not in markdown
    assert "Hardware for local runs: not stated" in markdown


def test_cli_takes_several_files_and_notes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    file_a = write_jsonl(tmp_path / "a.jsonl", [perfect(t) for t in TRUTHS])
    file_b = write_jsonl(tmp_path / "b.jsonl", [perfect(t, "model-b") for t in TRUTHS])
    notes = tmp_path / "notes.md"
    notes.write_text("Both are perfect.\n")

    code = main(
        [
            "--dataset", "v1",
            "--predictions", str(file_a), str(file_b),
            "--notes", str(notes),
            "--out", str(tmp_path / "out"),
        ]
    )  # fmt: skip

    assert code == 0
    (markdown,) = (tmp_path / "out").glob("*-v1-model-a-vs-model-b.md")
    assert "Both are perfect." in markdown.read_text()
    assert "wrote" in capsys.readouterr().out
