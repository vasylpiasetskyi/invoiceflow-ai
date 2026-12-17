"""Error analysis: what each model got wrong, per field, per line item and per document.

    uv run python -m evals.analyze --dataset v1 --predictions evals/runs/v1-qwen3.5-4b.jsonl

It uses the same matching rules as the scores (`evals.metrics`), so every error listed
here is an error counted in the report. It lists facts only: truth and predicted value
side by side. Causes ("took the buyer's VAT ID") are written by a person who reads this
output, never guessed by code or a model.
"""

import argparse
from collections import Counter, defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any

from evals.dataset.build import DATASETS
from evals.dataset.models import DocumentTruth
from evals.loading import PredictionsError, load_prediction_files, load_truths
from evals.metrics import FIELDS, field_matches, pair_line_items, row_matches
from evals.predictions import Prediction
from invoiceflow.extraction.schema import LineItem

DEFAULT_WORST = 10
NO_PREDICTION = "no prediction"
MAX_VALUE_CHARS = 40


class ErrorKind(StrEnum):
    WRONG = "wrong"  # both have a value, and they differ after normalization
    MISSING = "missing"  # the document has the value, the prediction does not
    INVENTED = "invented"  # the prediction has a value the document does not


@dataclass(frozen=True)
class FieldError:
    field: str
    kind: ErrorKind
    truth: Any
    predicted: Any


@dataclass(frozen=True)
class DocumentErrors:
    doc_id: str
    layout: str
    truth_rows: int
    failure: str | None = None  # why there is no extraction at all
    fields: list[FieldError] = field(default_factory=list)
    format_only: list[str] = field(default_factory=list)  # right only after normalization
    rows_wrong: list[tuple[LineItem, LineItem]] = field(default_factory=list)
    rows_missing: list[LineItem] = field(default_factory=list)
    rows_extra: list[LineItem] = field(default_factory=list)

    @property
    def error_count(self) -> int:
        """Wrong fields plus wrong, missing and extra rows. A failure counts as all wrong."""
        if self.failure is not None:
            return len(FIELDS) + self.truth_rows
        rows = len(self.rows_wrong) + len(self.rows_missing) + len(self.rows_extra)
        return len(self.fields) + rows

    @property
    def correct(self) -> bool:
        return self.error_count == 0


@dataclass(frozen=True)
class ModelAnalysis:
    model: str
    prompt_version: str
    documents: list[DocumentErrors]

    @property
    def failures(self) -> list[DocumentErrors]:
        return [doc for doc in self.documents if doc.failure is not None]

    def field_counts(self) -> dict[str, Counter[ErrorKind]]:
        counts: dict[str, Counter[ErrorKind]] = {name: Counter() for name in FIELDS}
        for doc in self.documents:
            for error in doc.fields:
                counts[error.field][error.kind] += 1
        return counts

    def format_only_counts(self) -> Counter[str]:
        return Counter(name for doc in self.documents for name in doc.format_only)

    @property
    def unpredicted(self) -> list[DocumentErrors]:
        return [doc for doc in self.documents if doc.failure == NO_PREDICTION]

    def worst(self, count: int) -> list[DocumentErrors]:
        """Documents with the most errors. Those without a prediction are counted, not listed."""
        with_errors = [
            doc for doc in self.documents if not doc.correct and doc.failure != NO_PREDICTION
        ]
        return sorted(with_errors, key=lambda doc: (-doc.error_count, doc.doc_id))[:count]


def analyze_document(truth: DocumentTruth, prediction: Prediction | None) -> DocumentErrors:
    rows = len(truth.invoice.line_items)
    if prediction is None:
        return DocumentErrors(truth.doc_id, truth.layout, rows, failure=NO_PREDICTION)
    invoice = prediction.invoice
    if invoice is None:
        reason = prediction.error or "extraction failed"
        if prediction.validation_problems:
            reason += f" ({'; '.join(prediction.validation_problems)})"
        return DocumentErrors(truth.doc_id, truth.layout, rows, failure=reason)

    errors: list[FieldError] = []
    format_only: list[str] = []
    for name in FIELDS:
        expected, got = getattr(truth.invoice, name), getattr(invoice, name)
        exact, normalized = field_matches(name, expected, got)
        if normalized:
            if not exact:
                format_only.append(name)
            continue
        if got is None:
            kind = ErrorKind.MISSING
        elif expected is None:
            kind = ErrorKind.INVENTED
        else:
            kind = ErrorKind.WRONG
        errors.append(FieldError(name, kind, expected, got))

    pairing = pair_line_items(truth.invoice.line_items, invoice.line_items)
    return DocumentErrors(
        doc_id=truth.doc_id,
        layout=truth.layout,
        truth_rows=rows,
        fields=errors,
        format_only=format_only,
        rows_wrong=[(t, p) for t, p in pairing.pairs if not row_matches(t, p)],
        rows_missing=pairing.missing,
        rows_extra=pairing.extra,
    )


def analyze(
    truths: Sequence[DocumentTruth], predictions: Sequence[Prediction]
) -> list[ModelAnalysis]:
    """One analysis per model and prompt version, over every truth document."""
    groups: dict[tuple[str, str], dict[str, Prediction]] = defaultdict(dict)
    for prediction in predictions:
        groups[(prediction.model, prediction.prompt_version)][prediction.doc_id] = prediction
    return [
        ModelAnalysis(
            model=model,
            prompt_version=prompt,
            documents=[analyze_document(truth, by_doc.get(truth.doc_id)) for truth in truths],
        )
        for (model, prompt), by_doc in sorted(groups.items())
    ]


def render_markdown(
    analyses: Sequence[ModelAnalysis], worst: int = DEFAULT_WORST, level: int = 1
) -> str:
    """Markdown with `level` as the top heading level (2 inside a quality report)."""
    parts = [f"{'#' * level} Error analysis", ""]
    for analysis in analyses:
        parts += _render_model(analysis, worst, level + 1)
    return "\n".join(parts).rstrip() + "\n"


def _render_model(analysis: ModelAnalysis, worst: int, level: int) -> list[str]:
    title, section = "#" * level, "#" * (level + 1)
    docs = analysis.documents
    correct = sum(doc.correct for doc in docs)
    lines = [
        f"{title} {analysis.model} (prompt {analysis.prompt_version})",
        "",
        f"{correct} of {len(docs)} documents fully correct; "
        f"{len(analysis.failures)} failed extractions.",
        "",
    ]

    if analysis.unpredicted:
        lines += [
            f"{len(analysis.unpredicted)} documents have no prediction (counted as failed, "
            "not listed below).",
            "",
        ]
    failures = Counter(_failure_kind(doc.failure) for doc in analysis.failures if doc.failure)
    if failures:
        listed = ", ".join(f"{kind} {count}" for kind, count in sorted(failures.items()))
        lines += [f"Failed extractions by reason: {listed}.", ""]

    lines += [
        f"{section} Header fields",
        "",
        "| Field | Wrong | Missing | Invented | Right only after normalization |",
        "|---|---:|---:|---:|---:|",
    ]
    counts, format_only = analysis.field_counts(), analysis.format_only_counts()
    for name in FIELDS:
        kinds = counts[name]
        lines.append(
            f"| {name} | {kinds[ErrorKind.WRONG]} | {kinds[ErrorKind.MISSING]} | "
            f"{kinds[ErrorKind.INVENTED]} | {format_only[name]} |"
        )

    ok_docs = [doc for doc in docs if doc.failure is None]
    lines += [
        "",
        f"{section} Line items",
        "",
        f"In {len(ok_docs)} extracted documents with "
        f"{sum(doc.truth_rows for doc in ok_docs)} rows: "
        f"{sum(len(doc.rows_wrong) for doc in ok_docs)} rows with a wrong value, "
        f"{sum(len(doc.rows_missing) for doc in ok_docs)} missing, "
        f"{sum(len(doc.rows_extra) for doc in ok_docs)} extra.",
        "",
        f"{section} Documents with errors by layout",
        "",
        "| Layout | Documents | With errors |",
        "|---|---:|---:|",
    ]
    by_layout: dict[str, list[DocumentErrors]] = defaultdict(list)
    for doc in docs:
        by_layout[doc.layout].append(doc)
    for layout, layout_docs in sorted(by_layout.items()):
        with_errors = sum(not doc.correct for doc in layout_docs)
        lines.append(f"| {layout} | {len(layout_docs)} | {with_errors} |")

    chosen = analysis.worst(worst)
    lines += ["", f"{section} Worst {len(chosen)} documents", ""]
    if not chosen:
        return [*lines, "No document has an error.", ""]
    lines += [
        "| Document | Layout | Errors | What is wrong (truth → predicted) |",
        "|---|---|---:|---|",
    ]
    for doc in chosen:
        lines.append(f"| {doc.doc_id} | {doc.layout} | {doc.error_count} | {_details(doc)} |")
    return [*lines, ""]


def _details(doc: DocumentErrors) -> str:
    if doc.failure is not None:
        return _cell(f"failed: {doc.failure}", limit=160)
    parts = [
        f"{error.field} {error.kind}: {_value(error.truth)} → {_value(error.predicted)}"
        for error in doc.fields
    ]
    if doc.rows_wrong:
        examples = "; ".join(_row_diff(t, p) for t, p in doc.rows_wrong[:2])
        more = f" (+{len(doc.rows_wrong) - 2} more)" if len(doc.rows_wrong) > 2 else ""
        parts.append(f"{len(doc.rows_wrong)} rows wrong: {examples}{more}")
    if doc.rows_missing:
        parts.append(f"{len(doc.rows_missing)} of {doc.truth_rows} rows missing")
    if doc.rows_extra:
        parts.append(f"{len(doc.rows_extra)} extra rows")
    return _cell("; ".join(parts), limit=400)


def _row_diff(truth: LineItem, predicted: LineItem) -> str:
    changed = [
        f"{name} {_value(getattr(truth, name))} → {_value(getattr(predicted, name))}"
        for name in ("quantity", "unit_price", "amount")
        if getattr(truth, name) != getattr(predicted, name)
    ]
    return f"{_value(truth.description)}: {', '.join(changed)}"


def _failure_kind(failure: str) -> str:
    return failure.split(" (", 1)[0].split(":", 1)[0]


def _value(value: Any) -> str:
    text = "empty" if value is None else str(value)
    return text if len(text) <= MAX_VALUE_CHARS else text[: MAX_VALUE_CHARS - 1] + "…"


def _cell(text: str, limit: int) -> str:
    """Safe inside a markdown table cell."""
    text = text.replace("\n", " ").replace("|", "\\|")
    return text if len(text) <= limit else text[: limit - 1] + "…"


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="List what each model got wrong.")
    parser.add_argument("--dataset", required=True, help="dataset version, for example v1")
    parser.add_argument(
        "--predictions", type=Path, nargs="+", required=True, help="JSON Lines files"
    )
    parser.add_argument("--worst", type=int, default=DEFAULT_WORST, help="documents to list")
    parser.add_argument("--out", type=Path, help="markdown file (default: print)")
    args = parser.parse_args(argv)

    try:
        truths = load_truths(DATASETS / args.dataset)
        doc_ids = {truth.doc_id for truth in truths}
        predictions = load_prediction_files(args.predictions, doc_ids)
    except PredictionsError as error:
        parser.exit(2, f"error: {error}\n")
    markdown = render_markdown(analyze(truths, predictions), worst=args.worst)
    if args.out is None:
        print(markdown, end="")
    else:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(markdown)
        print(f"wrote {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
