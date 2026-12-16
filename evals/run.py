"""Score a predictions file against a dataset version and write a quality report.

    uv run python -m evals.run --dataset v1 --predictions runs/qwen.jsonl --hardware "..."

The predictions file is JSON Lines, one `evals.predictions.Prediction` per line. It
may hold several models and prompt versions; each pair is scored separately and the
report shows them side by side.
"""

import argparse
import hashlib
import json
import re
import subprocess
from collections import defaultdict
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path

from pydantic import ValidationError

from evals.dataset.build import DATASETS, REPO
from evals.dataset.manifest import load_manifest, verify
from evals.dataset.models import DocumentTruth
from evals.metrics import score_model
from evals.predictions import Prediction
from evals.report import ReportHeader, Run, render_markdown, report_to_dict

REPORTS = REPO / "evals" / "reports"
RUNS = REPO / "evals" / "runs"
# Outputs of runs and reports, not code: they never make the tree count as changed.
OUTPUT_DIRS = ("evals/runs", "evals/reports")


class PredictionsError(ValueError):
    """The predictions file cannot be scored as it is."""


def load_truths(dataset_dir: Path) -> list[DocumentTruth]:
    """Ground truth of a dataset version, after checking its files against the manifest."""
    errors = verify(dataset_dir)
    if errors:
        raise PredictionsError(f"dataset {dataset_dir.name} does not match its manifest: {errors}")
    paths = sorted((dataset_dir / "documents").glob("*.json"))
    return [DocumentTruth.model_validate_json(path.read_text()) for path in paths]


def load_predictions(path: Path, doc_ids: set[str]) -> list[Prediction]:
    """Read and check a predictions file. Any bad line stops the run with its line number."""
    predictions: list[Prediction] = []
    seen: set[tuple[str, str, str]] = set()
    for number, line in enumerate(path.read_text().splitlines(), start=1):
        if not line.strip():
            continue
        try:
            prediction = Prediction.model_validate_json(line)
        except ValidationError as error:
            raise PredictionsError(f"{path.name} line {number}: {error}") from error
        if prediction.doc_id not in doc_ids:
            raise PredictionsError(f"{path.name} line {number}: unknown doc_id {prediction.doc_id}")
        key = (prediction.model, prediction.prompt_version, prediction.doc_id)
        if key in seen:
            raise PredictionsError(
                f"{path.name} line {number}: second prediction for {prediction.doc_id} "
                f"by {prediction.model} (prompt {prediction.prompt_version})"
            )
        seen.add(key)
        predictions.append(prediction)
    if not predictions:
        raise PredictionsError(f"{path.name} has no predictions")
    return predictions


def score_runs(truths: list[DocumentTruth], predictions: list[Prediction]) -> list[Run]:
    """Score each model and prompt version. Documents it did not predict count as failed."""
    groups: dict[tuple[str, str], dict[str, Prediction]] = defaultdict(dict)
    for prediction in predictions:
        groups[(prediction.model, prediction.prompt_version)][prediction.doc_id] = prediction
    return [
        Run(model=model, prompt_version=prompt, metrics=score_model(truths, by_doc))
        for (model, prompt), by_doc in sorted(groups.items())
    ]


def git_describe(repo: Path, ignore: Sequence[str] = OUTPUT_DIRS) -> str:
    """The current commit, marked `-dirty` when the tree has uncommitted changes.

    Changes under `ignore` (run and report outputs) do not count.
    """

    def git(*args: str) -> str:
        result = subprocess.run(  # noqa: S603
            ["git", *args],  # noqa: S607
            cwd=repo,
            capture_output=True,
            text=True,
            check=True,
        )
        return result.stdout.strip()

    commit = git("rev-parse", "HEAD")
    excluded = [f":(exclude){path}" for path in ignore]
    return f"{commit}-dirty" if git("status", "--porcelain", "--", ".", *excluded) else commit


def hardware_from_meta(predictions_path: Path) -> str | None:
    """The hardware that `evals.extract` recorded next to the predictions, if any."""
    meta = predictions_path.with_suffix(".meta.json")
    if not meta.exists():
        return None
    hardware = json.loads(meta.read_text()).get("hardware")
    return hardware if isinstance(hardware, str) else None


def report_name(date: str, dataset: str, runs: list[Run]) -> str:
    models = "-vs-".join(sorted({run.model for run in runs}))
    return re.sub(r"[^a-z0-9.-]+", "-", f"{date}-{dataset}-{models}".lower()).strip("-")


def write_report(
    *,
    dataset: str,
    predictions_path: Path,
    out_dir: Path,
    hardware: str | None = None,
    name: str | None = None,
    datasets: Path = DATASETS,
    git_commit: str | None = None,
    today: str | None = None,
) -> tuple[Path, Path]:
    """Score and write `<name>.md` and `<name>.json`. Never overwrites a report."""
    dataset_dir = datasets / dataset
    truths = load_truths(dataset_dir)
    predictions = load_predictions(predictions_path, {truth.doc_id for truth in truths})
    runs = score_runs(truths, predictions)

    if hardware is None:
        hardware = hardware_from_meta(predictions_path)
    date = today or datetime.now(UTC).date().isoformat()
    header = ReportHeader(
        date=date,
        git_commit=git_commit or git_describe(REPO),
        dataset_version=dataset,
        dataset_commit=load_manifest(dataset_dir)["generator_commit"],
        documents=len(truths),
        predictions_file=predictions_path.name,
        predictions_sha256=hashlib.sha256(predictions_path.read_bytes()).hexdigest(),
        hardware=hardware,
    )

    base = name or report_name(date, dataset, runs)
    markdown_path, json_path = out_dir / f"{base}.md", out_dir / f"{base}.json"
    for path in (markdown_path, json_path):
        if path.exists():
            raise FileExistsError(f"{path} exists; reports are never overwritten (use --name)")
    out_dir.mkdir(parents=True, exist_ok=True)
    markdown_path.write_text(render_markdown(header, runs))
    json_path.write_text(json.dumps(report_to_dict(header, runs), indent=2) + "\n")
    return markdown_path, json_path


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Score predictions and write a quality report.")
    parser.add_argument("--dataset", required=True, help="dataset version, for example v1")
    parser.add_argument("--predictions", type=Path, required=True, help="JSON Lines file")
    parser.add_argument("--out", type=Path, default=REPORTS, help="folder for the report")
    parser.add_argument(
        "--hardware", help="machine used for local models (default: from <predictions>.meta.json)"
    )
    parser.add_argument("--name", help="report file name without extension")
    args = parser.parse_args(argv)

    try:
        markdown_path, json_path = write_report(
            dataset=args.dataset,
            predictions_path=args.predictions,
            out_dir=args.out,
            hardware=args.hardware,
            name=args.name,
        )
    except (PredictionsError, FileExistsError) as error:
        parser.exit(2, f"error: {error}\n")
    print(f"wrote {markdown_path} and {json_path.name}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
