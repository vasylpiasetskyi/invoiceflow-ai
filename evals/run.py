"""Score predictions files against a dataset version and write a quality report.

    uv run python -m evals.run --dataset v1 \\
        --predictions evals/runs/v1-qwen3.5-4b.jsonl evals/runs/v1-qwen3.5-9b.jsonl \\
        --notes findings.md --checks

A predictions file is JSON Lines, one `evals.predictions.Prediction` per line. The files
may hold several models and prompt versions; each pair is scored separately and the
report shows them side by side, with an error analysis per model. Run details that
`evals.extract` wrote next to a file (`<name>.meta.json`) go into the report. Findings
written by a person (`--notes`, markdown) go in their own section. With `--checks`, the
business checks run on the extracted invoices (no LLM calls) and the report scores them;
`--routing` also routes each document by the review rules and scores the routing.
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

from evals.analyze import DEFAULT_WORST, analyze
from evals.check_scoring import (
    GROUND_TRUTH,
    REFERENCE_DATES,
    ChecksSetup,
    apply_checks,
    dataset_vendor,
    ground_truth_run,
)
from evals.dataset.build import DATASETS, REPO
from evals.dataset.manifest import load_manifest
from evals.dataset.models import DocumentTruth
from evals.loading import (
    PredictionsError,
    load_prediction_files,
    load_predictions,
    load_truths,
    read_run_meta,
)
from evals.metrics import score_model
from evals.predictions import Prediction
from evals.report import (
    ChecksSection,
    PredictionsFile,
    ReportHeader,
    RoutingSection,
    Run,
    render_markdown,
    report_to_dict,
)
from invoiceflow.checks import CHECKS_VERSION, CheckContext, CheckSettings
from invoiceflow.review import ROUTING_VERSION

__all__ = [
    "PredictionsError",
    "git_describe",
    "load_predictions",
    "load_truths",
    "main",
    "report_name",
    "score_runs",
    "write_report",
]

REPORTS = REPO / "evals" / "reports"
RUNS = REPO / "evals" / "runs"
# Outputs of runs and reports, not code: they never make the tree count as changed.
OUTPUT_DIRS = ("evals/runs", "evals/reports")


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


def report_name(date: str, dataset: str, runs: list[Run]) -> str:
    models = "-vs-".join(sorted({run.model for run in runs}))
    return re.sub(r"[^a-z0-9.-]+", "-", f"{date}-{dataset}-{models}".lower()).strip("-")


def describe_file(path: Path) -> PredictionsFile:
    resolved = path.resolve()
    shown = resolved.relative_to(REPO) if resolved.is_relative_to(REPO) else Path(path.name)
    return PredictionsFile(
        file=shown.as_posix(),
        sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
        run=read_run_meta(path),
    )


def hardware_from_runs(files: Sequence[PredictionsFile]) -> str | None:
    """The hardware the run details name; several machines are listed in file order."""
    found: list[str] = []
    for item in files:
        hardware = (item.run or {}).get("hardware")
        if isinstance(hardware, str) and hardware not in found:
            found.append(hardware)
    return "; ".join(found) or None


def write_report(
    *,
    dataset: str,
    predictions_paths: Sequence[Path],
    out_dir: Path,
    hardware: str | None = None,
    name: str | None = None,
    notes: str | None = None,
    worst: int = DEFAULT_WORST,
    datasets: Path = DATASETS,
    git_commit: str | None = None,
    today: str | None = None,
    checks: bool = False,
    routing: bool = False,
) -> tuple[Path, Path]:
    """Score and write `<name>.md` and `<name>.json`. Never overwrites a report."""
    dataset_dir = datasets / dataset
    truths = load_truths(dataset_dir)
    predictions = load_prediction_files(predictions_paths, {truth.doc_id for truth in truths})
    checks_section: ChecksSection | None = None
    if checks or routing:
        predictions, checks_section = _run_checks(
            dataset, dataset_dir, truths, predictions, routing=routing
        )
    runs = score_runs(truths, predictions)

    files = [describe_file(path) for path in predictions_paths]
    date = today or datetime.now(UTC).date().isoformat()
    header = ReportHeader(
        date=date,
        git_commit=git_commit or git_describe(REPO),
        dataset_version=dataset,
        dataset_commit=load_manifest(dataset_dir)["generator_commit"],
        documents=len(truths),
        predictions=files,
        hardware=hardware or hardware_from_runs(files),
    )

    base = name or report_name(date, dataset, runs)
    markdown_path, json_path = out_dir / f"{base}.md", out_dir / f"{base}.json"
    for path in (markdown_path, json_path):
        if path.exists():
            raise FileExistsError(f"{path} exists; reports are never overwritten (use --name)")
    out_dir.mkdir(parents=True, exist_ok=True)
    analyses = analyze(truths, predictions)
    markdown_path.write_text(
        render_markdown(
            header, runs, analyses=analyses, notes=notes, worst=worst, checks=checks_section
        )
    )
    json_path.write_text(json.dumps(report_to_dict(header, runs, checks_section), indent=2) + "\n")
    return markdown_path, json_path


def _run_checks(
    dataset: str,
    dataset_dir: Path,
    truths: list[DocumentTruth],
    predictions: list[Prediction],
    *,
    routing: bool,
) -> tuple[list[Prediction], ChecksSection]:
    """Fill each prediction's `problems` from the business checks (and its `route`, with
    routing), and do the same for the truth."""
    if dataset not in REFERENCE_DATES:
        raise PredictionsError(f"no reference date for the checks on dataset {dataset}")
    setup = ChecksSetup(CHECKS_VERSION, REFERENCE_DATES[dataset], CheckSettings())
    context = CheckContext(
        today=setup.reference_date, settings=setup.settings, vendor=dataset_vendor(dataset_dir)
    )
    checked = [
        ground_truth_run(truths, context, routing=routing),
        *apply_checks(truths, predictions, context, routing=routing),
    ]
    truth_run, model_runs = checked[0], checked[1:]
    section = ChecksSection(
        setup=setup,
        ground_truth=Run(
            model=GROUND_TRUTH,
            prompt_version=CHECKS_VERSION,
            metrics=score_model(truths, {p.doc_id: p for p in truth_run.predictions}),
        ),
        date_alarms={run.label: run.date_alarms for run in checked},
        flags={run.label: run.flags for run in checked},
        routing=(
            RoutingSection(
                version=ROUTING_VERSION,
                reasons={run.label: dict(run.reasons) for run in checked},
                problems_auto_approved={run.label: run.problems_auto_approved for run in checked},
                injected=sum(1 for truth in truths if truth.problems),
            )
            if routing
            else None
        ),
    )
    return [p for run in model_runs for p in run.predictions], section


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Score predictions and write a quality report.")
    parser.add_argument("--dataset", required=True, help="dataset version, for example v1")
    parser.add_argument(
        "--predictions", type=Path, nargs="+", required=True, help="JSON Lines files"
    )
    parser.add_argument("--out", type=Path, default=REPORTS, help="folder for the report")
    parser.add_argument(
        "--hardware", help="machine used for local models (default: from the run details)"
    )
    parser.add_argument("--name", help="report file name without extension")
    parser.add_argument("--notes", type=Path, help="markdown file with findings written by hand")
    parser.add_argument(
        "--worst", type=int, default=DEFAULT_WORST, help="documents listed per model"
    )
    parser.add_argument(
        "--checks",
        action="store_true",
        help="run the business checks on the extracted invoices and score them",
    )
    parser.add_argument(
        "--routing",
        action="store_true",
        help="also route each document by the review rules and score the routing "
        "(implies --checks)",
    )
    args = parser.parse_args(argv)

    try:
        notes = args.notes.read_text() if args.notes else None
        markdown_path, json_path = write_report(
            dataset=args.dataset,
            predictions_paths=args.predictions,
            out_dir=args.out,
            hardware=args.hardware,
            name=args.name,
            notes=notes,
            worst=args.worst,
            checks=args.checks,
            routing=args.routing,
        )
    except (PredictionsError, FileExistsError, FileNotFoundError) as error:
        parser.exit(2, f"error: {error}\n")
    print(f"wrote {markdown_path} and {json_path.name}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
