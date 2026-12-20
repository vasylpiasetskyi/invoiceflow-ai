"""Turn metrics into a quality report: markdown for people, JSON with the same numbers."""

from collections.abc import Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from evals.analyze import DEFAULT_WORST, ModelAnalysis
from evals.analyze import render_markdown as render_analysis
from evals.check_scoring import ChecksSetup, Flag
from evals.dataset.models import ProblemKind
from evals.metrics import SCORING_RULES, LineItemScore, ModelMetrics, Ratio

# 2: several predictions files, each with its run details.
# 3: business checks: setup, a ground-truth run, and every miss and false alarm.
# 4: routing: the routing version, reasons per run, injected problems auto-approved.
REPORT_FORMAT_VERSION = 4


@dataclass(frozen=True)
class Run:
    """One model and prompt version, scored."""

    model: str
    prompt_version: str
    metrics: ModelMetrics

    @property
    def label(self) -> str:
        return f"{self.model} (prompt {self.prompt_version})"


@dataclass(frozen=True)
class PredictionsFile:
    file: str
    sha256: str
    run: dict[str, Any] | None = None  # what `evals.extract` recorded, if it made the file


@dataclass(frozen=True)
class ReportHeader:
    date: str
    git_commit: str
    dataset_version: str
    dataset_commit: str
    documents: int
    predictions: list[PredictionsFile] = field(default_factory=list)
    hardware: str | None = None


@dataclass(frozen=True)
class RoutingSection:
    """The review routing, when the report ran it (`evals.run --routing`)."""

    version: str
    reasons: dict[str, dict[str, int]]  # documents per reason, by run label
    problems_auto_approved: dict[str, list[str]]  # doc ids, by run label
    injected: int  # documents with an injected problem


@dataclass(frozen=True)
class ChecksSection:
    """The business checks, when the report ran them (`evals.run --checks`)."""

    setup: ChecksSetup
    ground_truth: Run  # the same checks on the printed values
    date_alarms: dict[str, int]  # by run label, ground truth included
    flags: dict[str, list[Flag]]  # misses and false alarms, by run label
    routing: RoutingSection | None = None


# JSON -----------------------------------------------------------------------------------


def _ratio(ratio: Ratio) -> dict[str, Any]:
    interval = ratio.interval
    return {
        "successes": ratio.successes,
        "total": ratio.total,
        "value": ratio.value,
        "ci95": list(interval) if interval else None,
    }


def _money(value: Decimal | None) -> str | None:
    return None if value is None else str(value)


def _lines(lines: LineItemScore) -> dict[str, Any]:
    return {
        "correct": lines.correct,
        "predicted": lines.predicted,
        "truth": lines.truth,
        "precision": _ratio(lines.precision),
        "recall": _ratio(lines.recall),
        "f1": lines.f1,
    }


def metrics_to_dict(metrics: ModelMetrics) -> dict[str, Any]:
    cost = metrics.cost_latency
    routing = metrics.routing
    return {
        "documents": metrics.documents,
        "failed_extractions": metrics.failed_extractions,
        "document_all_correct": _ratio(metrics.document_all_correct),
        "header_all_correct": _ratio(metrics.header_all_correct),
        "fields": {
            score.field: {"exact": _ratio(score.exact), "normalized": _ratio(score.normalized)}
            for score in metrics.fields
        },
        "line_items": _lines(metrics.line_items),
        "checks": None
        if metrics.checks is None
        else {
            score.kind.value: {
                "precision": _ratio(score.precision),
                "recall": _ratio(score.recall),
            }
            for score in metrics.checks
        },
        "routing": None
        if routing is None
        else {
            "auto_approved": _ratio(routing.auto_approved),
            "wrong_caught": _ratio(routing.wrong_caught),
            "auto_approved_wrong": _ratio(routing.auto_approved_wrong),
        },
        "cost_latency": {
            "documents_with_cost": cost.documents_with_cost,
            "total_cost_usd": _money(cost.total_cost_usd),
            "mean_cost_usd": _money(cost.mean_cost_usd),
            "latency_p50_ms": cost.latency_p50_ms,
            "latency_p95_ms": cost.latency_p95_ms,
        },
    }


def checks_to_dict(checks: ChecksSection) -> dict[str, Any]:
    return {
        "setup": checks.setup.to_dict(),
        "ground_truth": metrics_to_dict(checks.ground_truth.metrics)["checks"],
        "date_sanity_false_alarms": checks.date_alarms,
        "flags": {
            label: [
                {"doc_id": f.doc_id, "kind": f.kind, "problem": f.problem, "detail": f.detail}
                for f in flags
            ]
            for label, flags in checks.flags.items()
        },
        "routing": _routing_to_dict(checks),
    }


def _routing_to_dict(checks: ChecksSection) -> dict[str, Any] | None:
    routing = checks.routing
    if routing is None:
        return None
    return {
        "version": routing.version,
        "ground_truth": metrics_to_dict(checks.ground_truth.metrics)["routing"],
        "reasons": routing.reasons,
        "injected_problems": routing.injected,
        "injected_problems_auto_approved": routing.problems_auto_approved,
    }


def report_to_dict(
    header: ReportHeader, runs: list[Run], checks: ChecksSection | None = None
) -> dict[str, Any]:
    return {
        "report_format_version": REPORT_FORMAT_VERSION,
        "business_checks": checks_to_dict(checks) if checks else None,
        "date": header.date,
        "git_commit": header.git_commit,
        "dataset": {
            "version": header.dataset_version,
            "synthetic": True,
            "documents": header.documents,
            "generator_commit": header.dataset_commit,
        },
        "predictions": [
            {"file": item.file, "sha256": item.sha256, "run": item.run}
            for item in header.predictions
        ],
        "hardware": header.hardware,
        "scoring_rules": list(SCORING_RULES),
        "runs": [
            {
                "model": run.model,
                "prompt_version": run.prompt_version,
                "metrics": metrics_to_dict(run.metrics),
            }
            for run in runs
        ],
    }


# Markdown -------------------------------------------------------------------------------

NOT_AVAILABLE = "n/a"


def percent(ratio: Ratio | None, *, interval: bool = True) -> str:
    if ratio is None or ratio.value is None:
        return NOT_AVAILABLE
    text = f"{ratio.value * 100:.1f}%"
    bounds = ratio.interval
    if interval and bounds:
        text += f" ({bounds[0] * 100:.1f}-{bounds[1] * 100:.1f})"
    return text


def _number(value: float | None, digits: int = 3) -> str:
    return NOT_AVAILABLE if value is None else f"{value:.{digits}f}"


def _cost(value: Decimal | None) -> str:
    return NOT_AVAILABLE if value is None else f"${value:.4f}"


def _latency(value: float | None) -> str:
    return NOT_AVAILABLE if value is None else f"{value:,.0f} ms"


def _table(header: list[str], rows: list[list[str]]) -> list[str]:
    lines = [
        "| " + " | ".join(header) + " |",
        "|" + "|".join(["---"] + ["---:"] * (len(header) - 1)) + "|",
    ]
    lines += ["| " + " | ".join(row) + " |" for row in rows]
    return lines


def _run_settings(files: Sequence[PredictionsFile]) -> list[str]:
    """How each predictions file was made, from its run details."""
    made = [item for item in files if item.run]
    if not made:
        return []

    def setting(item: PredictionsFile, name: str) -> str:
        value = (item.run or {}).get("settings", {}).get(name)
        return "server default" if value is None else str(value)

    def commits(item: PredictionsFile) -> str:
        return ", ".join(
            f"`{commit[:7]}{'-dirty' if commit.endswith('-dirty') else ''}`"
            for commit in (item.run or {}).get("git_commits", [])
        )

    def context(item: PredictionsFile) -> str:
        lengths = (item.run or {}).get("server_context_lengths") or []
        return ", ".join(str(length) for length in lengths) or "not recorded"

    rows = [
        [
            f"`{item.file}`",
            setting(item, "model"),
            setting(item, "prompt_version"),
            setting(item, "temperature"),
            setting(item, "reasoning_effort"),
            setting(item, "max_output_tokens"),
            context(item),
            commits(item),
        ]
        for item in made
    ]
    header = [
        "Predictions",
        "Model",
        "Prompt",
        "Temperature",
        "Reasoning effort",
        "Max output tokens",
        "Context (server)",
        "Code commit",
    ]
    return [
        "## Run settings",
        "",
        "| " + " | ".join(header) + " |",
        "|" + "|".join(["---"] * len(header)) + "|",
        *("| " + " | ".join(row) + " |" for row in rows),
        "",
    ]


def render_markdown(
    header: ReportHeader,
    runs: list[Run],
    *,
    analyses: Sequence[ModelAnalysis] = (),
    notes: str | None = None,
    worst: int = DEFAULT_WORST,
    checks: ChecksSection | None = None,
) -> str:
    columns = ["Metric", *(run.label for run in runs)]

    def row(name: str, cell: Any) -> list[str]:
        return [name, *(cell(run.metrics) for run in runs)]

    out = [
        f"# Quality report: dataset {header.dataset_version}, {header.date}",
        "",
        f"Scored on **synthetic** dataset {header.dataset_version} ({header.documents} "
        "documents). Numbers on synthetic data are an upper bound, not a prediction of "
        "accuracy on real invoices.",
        "",
        f"- Date: {header.date}",
        f"- Git commit: `{header.git_commit}`",
        f"- Dataset: {header.dataset_version}, generator commit `{header.dataset_commit[:12]}`",
        *(
            f"- Predictions: `{item.file}` (sha256 `{item.sha256[:12]}`)"
            for item in header.predictions
        ),
        f"- Hardware for local runs: {header.hardware or 'not stated'}",
        "- Runs: " + ", ".join(run.label for run in runs),
        "",
        "Percentages show the Wilson 95% interval in brackets.",
        "",
        "## Summary",
        "",
        *_table(
            columns,
            [
                row("Documents scored", lambda m: str(m.documents)),
                row("Failed extractions", lambda m: str(m.failed_extractions)),
                row("All fields and line items correct", lambda m: percent(m.document_all_correct)),
                row("All header fields correct", lambda m: percent(m.header_all_correct)),
                row("Line items F1", lambda m: _number(m.line_items.f1)),
                row(
                    "Wrong extractions sent to review",
                    lambda m: percent(m.routing and m.routing.wrong_caught),
                ),
                row("Auto-approved", lambda m: percent(m.routing and m.routing.auto_approved)),
                row(
                    "Auto-approved but wrong",
                    lambda m: percent(m.routing and m.routing.auto_approved_wrong),
                ),
                row("Cost per document", lambda m: _cost(m.cost_latency.mean_cost_usd)),
                row("Latency p50", lambda m: _latency(m.cost_latency.latency_p50_ms)),
                row("Latency p95", lambda m: _latency(m.cost_latency.latency_p95_ms)),
            ],
        ),
        "",
    ]
    if notes:
        out += ["## Findings (written by hand)", "", notes.strip(), ""]
    out += [
        *_run_settings(header.predictions),
        "## Fields",
        "",
        "Normalized match with interval; exact match after the slash.",
        "",
    ]
    field_names = [score.field for score in runs[0].metrics.fields] if runs else []
    out += _table(
        ["Field", *(run.label for run in runs)],
        [
            [
                name,
                *(
                    f"{percent(score.normalized)} / {percent(score.exact, interval=False)}"
                    for run in runs
                    for score in run.metrics.fields
                    if score.field == name
                ),
            ]
            for name in field_names
        ],
    )
    out += [
        "",
        "## Line items",
        "",
        *_table(
            columns,
            [
                row("Precision", lambda m: percent(m.line_items.precision)),
                row("Recall", lambda m: percent(m.line_items.recall)),
                row("F1", lambda m: _number(m.line_items.f1)),
                row(
                    "Rows correct / predicted / in truth",
                    lambda m: (
                        f"{m.line_items.correct} / {m.line_items.predicted} / {m.line_items.truth}"
                    ),
                ),
            ],
        ),
        "",
        "## Checks",
        "",
    ]
    if checks is not None:
        out += _checks_section(checks, runs)
        if checks.routing is not None:
            out += ["", "## Routing", ""]
            out += _routing_section(checks, checks.routing, runs)
    elif all(run.metrics.checks is None for run in runs):
        out.append("Not available: these predictions have no check results.")
    else:
        check_rows = [
            [f"{kind.value} {measure}", *(_check(run.metrics, kind, measure) for run in runs)]
            for kind in ProblemKind
            for measure in ("precision", "recall")
        ]
        out += _table(columns, check_rows)
    out += [
        "",
        "## Cost and latency",
        "",
        *_table(
            columns,
            [
                row("Documents with cost", lambda m: str(m.cost_latency.documents_with_cost)),
                row("Total cost", lambda m: _cost(m.cost_latency.total_cost_usd)),
                row("Cost per document", lambda m: _cost(m.cost_latency.mean_cost_usd)),
                row("Latency p50", lambda m: _latency(m.cost_latency.latency_p50_ms)),
                row("Latency p95", lambda m: _latency(m.cost_latency.latency_p95_ms)),
            ],
        ),
        "",
    ]
    if analyses:
        out += [render_analysis(analyses, worst=worst, level=2).rstrip(), ""]
    out += [
        "## How it is scored",
        "",
        *(f"- {rule}" for rule in SCORING_RULES),
        "",
    ]
    return "\n".join(out)


def _checks_section(checks: ChecksSection, runs: list[Run]) -> list[str]:
    setup = checks.setup
    settings = setup.settings
    all_runs = [checks.ground_truth, *runs]
    out = [
        f"Checks `{setup.version}` run on each run's extracted invoices, in document order "
        "(each document sees the earlier ones, as after uploads in that order), with the "
        "dataset's vendor master and purchase orders. A failed check counts as flagging "
        "the problem it is meant to catch: `required_fields` -> `missing_field`, "
        "`arithmetic` -> `wrong_total`, `po_match` -> `po_mismatch`, `duplicate` -> "
        "`duplicate`.",
        "",
        f"- Reference date for the date checks: {setup.reference_date}",
        f"- Tolerances: amounts {settings.amount_tolerance}; PO quantity "
        f"{settings.po_quantity_tolerance_percent}%, PO unit price "
        f"{settings.po_price_tolerance_percent}%; near duplicates within "
        f"{settings.duplicate_window_days} days; invoices at most "
        f"{settings.max_invoice_age_days} days old, payment terms at most "
        f"{settings.max_payment_term_days} days",
        "- The *ground truth* column runs the same checks on the printed values: it "
        "measures the check logic alone. The model columns add the effect of extraction "
        "errors.",
        "",
    ]
    rows = [
        [f"{kind.value} {measure}", *(_check(run.metrics, kind, measure) for run in all_runs)]
        for kind in ProblemKind
        for measure in ("precision", "recall")
    ]
    rows.append(
        [
            "date_sanity flags (all false alarms: none injected)",
            *(str(checks.date_alarms.get(_checks_label(checks, run), 0)) for run in all_runs),
        ]
    )
    out += _table(["Metric", "ground truth", *(run.label for run in runs)], rows)
    out += ["", "### Misses and false alarms", ""]
    for run in all_runs:
        label = _checks_label(checks, run)
        flags = checks.flags.get(label, [])
        out += [f"**{label}**: {len(flags) or 'none'}", ""]
        out += [f"- `{flag.doc_id}` {flag.kind}, {flag.problem}: {flag.detail}" for flag in flags]
        if flags:
            out.append("")
    return out


def _routing_section(checks: ChecksSection, routing: RoutingSection, runs: list[Run]) -> list[str]:
    all_runs = [checks.ground_truth, *runs]
    labels = [_checks_label(checks, run) for run in all_runs]
    out = [
        f"Routing `{routing.version}` sends a document to review when the model's answer "
        "was invalid, when a check failed, or when its supplier is seen for the first "
        "time; otherwise it is auto-approved. Documents are routed in dataset order with "
        "the checks above. A supplier counts as seen after its first document in the run, "
        "as if a reviewer approved that one. A wrong extraction is one with any field or "
        "line item different from the truth.",
        "",
    ]

    def ratio_row(name: str, pick: str) -> list[str]:
        return [
            name,
            *(
                percent(getattr(run.metrics.routing, pick))
                if run.metrics.routing
                else NOT_AVAILABLE
                for run in all_runs
            ),
        ]

    rows = [
        ratio_row("Auto-approved", "auto_approved"),
        ratio_row("Wrong extractions sent to review", "wrong_caught"),
        ratio_row("Auto-approved but wrong", "auto_approved_wrong"),
        [
            "Injected problems auto-approved",
            *(
                f"{len(routing.problems_auto_approved.get(label, []))} of {routing.injected}"
                for label in labels
            ),
        ],
    ]
    keys = sorted({key for label in labels for key in routing.reasons.get(label, {})})
    rows += [
        [f"Reason: {key}", *(str(routing.reasons.get(label, {}).get(key, 0)) for label in labels)]
        for key in keys
    ]
    out += _table(["Metric", "ground truth", *(run.label for run in runs)], rows)
    out += [
        "",
        "A document can have several reasons, so the reason rows count documents per "
        "reason and do not add up to the documents in review.",
    ]
    missed = {label: ids for label, ids in routing.problems_auto_approved.items() if ids}
    if missed:
        out += ["", "Injected problems that were auto-approved:", ""]
        out += [
            f"- **{label}**: {', '.join(f'`{i}`' for i in ids)}" for label, ids in missed.items()
        ]
    return out


def _checks_label(checks: ChecksSection, run: Run) -> str:
    """The key of a run in `checks.flags` and `checks.date_alarms`."""
    return checks.ground_truth.model if run is checks.ground_truth else run.label


def _check(metrics: ModelMetrics, kind: ProblemKind, measure: str) -> str:
    if metrics.checks is None:
        return NOT_AVAILABLE
    score = next(score for score in metrics.checks if score.kind is kind)
    return percent(score.precision if measure == "precision" else score.recall)
