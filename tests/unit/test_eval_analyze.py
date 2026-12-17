from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from evals.analyze import (
    ErrorKind,
    FieldError,
    analyze,
    analyze_document,
    main,
    render_markdown,
)
from evals.dataset.build import DATASETS
from evals.dataset.models import DocumentTruth
from evals.metrics import FIELDS
from evals.predictions import Prediction
from invoiceflow.extraction.schema import Invoice

DOCS = DATASETS / "v1" / "documents"


def truth(doc_id: str) -> DocumentTruth:
    return DocumentTruth.model_validate_json((DOCS / f"{doc_id}.json").read_text())


def predicted(
    doc_id: str, model: str = "model-a", invoice: Invoice | None = None, **changes: Any
) -> Prediction:
    """The truth of a document, with some fields changed, as one model's prediction."""
    base = invoice if invoice is not None else truth(doc_id).invoice
    return Prediction(
        doc_id=doc_id,
        model=model,
        prompt_version="extraction-v1",
        invoice=base.model_copy(update=changes),
    )


def failed(doc_id: str, error: str, problems: list[str] | None = None) -> Prediction:
    return Prediction(
        doc_id=doc_id,
        model="model-a",
        prompt_version="extraction-v1",
        invoice=None,
        error=error,
        validation_problems=problems or [],
    )


def test_perfect_prediction_has_no_errors() -> None:
    errors = analyze_document(truth("inv-0001"), predicted("inv-0001"))

    assert errors.correct
    assert errors.error_count == 0
    assert errors.format_only == []


def test_field_errors_are_wrong_missing_or_invented() -> None:
    # inv-0002 has no invoice date printed (an injected missing_field problem).
    prediction = predicted(
        "inv-0002",
        supplier_tax_id="GB418229057",
        po_number=None,
        invoice_date=date(2026, 5, 24),
    )

    errors = analyze_document(truth("inv-0002"), prediction)

    assert errors.fields == [
        FieldError("supplier_tax_id", ErrorKind.WRONG, "DE218401107", "GB418229057"),
        FieldError("invoice_date", ErrorKind.INVENTED, None, date(2026, 5, 24)),
        FieldError("po_number", ErrorKind.MISSING, "PO-2026-07042", None),
    ]
    assert errors.error_count == 3


def test_a_value_right_after_normalization_is_not_an_error() -> None:
    prediction = predicted(
        "inv-0001", supplier_name="QUELLMARK LOGISTICS LTD.", supplier_tax_id="GB 068 124 158"
    )

    errors = analyze_document(truth("inv-0001"), prediction)

    assert errors.correct
    assert errors.format_only == ["supplier_name", "supplier_tax_id"]


def test_line_item_errors_are_wrong_missing_or_extra() -> None:
    rows = list(truth("inv-0001").invoice.line_items)
    changed = rows[0].model_copy(update={"amount": Decimal("643.00")})
    invented = rows[1].model_copy(update={"description": "Gift card"})
    prediction = predicted("inv-0001", line_items=[changed, *rows[1:-1], invented])

    errors = analyze_document(truth("inv-0001"), prediction)

    assert [(t.amount, p.amount) for t, p in errors.rows_wrong] == [
        (Decimal("643.60"), Decimal("643.00"))
    ]
    assert errors.rows_missing == [rows[-1]]
    assert errors.rows_extra == [invented]
    assert errors.error_count == 3


def test_failed_and_absent_predictions_count_as_all_wrong() -> None:
    doc = truth("inv-0001")
    bad = failed("inv-0001", "invalid", ["tax_amount: expected a number, got 'VAT'"])

    errors = analyze_document(doc, bad)

    assert errors.failure == "invalid (tax_amount: expected a number, got 'VAT')"
    assert errors.error_count == len(FIELDS) + 12
    assert analyze_document(doc, None).failure == "no prediction"


def test_worst_documents_come_first_and_ties_go_by_id() -> None:
    truths = [truth(doc_id) for doc_id in ("inv-0001", "inv-0002", "inv-0003", "inv-0004")]
    predictions = [
        predicted("inv-0001", supplier_tax_id="X1"),
        failed("inv-0002", "truncated"),
        predicted("inv-0003", supplier_tax_id="X3", po_number=None),
        predicted("inv-0004"),
    ]

    [analysis] = analyze(truths, predictions)

    assert [doc.doc_id for doc in analysis.worst(10)] == ["inv-0002", "inv-0003", "inv-0001"]
    assert [doc.doc_id for doc in analysis.worst(1)] == ["inv-0002"]


def test_each_model_is_analysed_separately() -> None:
    truths = [truth("inv-0001")]
    analyses = analyze(
        truths,
        [predicted("inv-0001", model="model-b", supplier_tax_id="X"), predicted("inv-0001")],
    )

    assert [(a.model, a.documents[0].correct) for a in analyses] == [
        ("model-a", True),
        ("model-b", False),
    ]


def test_markdown_lists_counts_and_the_worst_documents() -> None:
    truths = [truth(doc_id) for doc_id in ("inv-0001", "inv-0002", "inv-0003")]
    analyses = analyze(
        truths,
        [
            predicted("inv-0001", supplier_tax_id="GB418229057", supplier_name="A | B"),
            failed("inv-0002", "invalid", ["currency: expected a 3-letter code"]),
            predicted("inv-0003"),
        ],
    )

    markdown = render_markdown(analyses, worst=5)

    assert "## model-a (prompt extraction-v1)" in markdown
    assert "1 of 3 documents fully correct; 1 failed extractions." in markdown
    assert "Failed extractions by reason: invalid 1." in markdown
    assert "| supplier_tax_id | 1 | 0 | 0 | 0 |" in markdown
    assert "| compact | 1 | 1 |" in markdown
    assert "### Worst 2 documents" in markdown
    assert "supplier_tax_id wrong: GB068124158 → GB418229057" in markdown
    assert "A \\| B" in markdown  # a pipe in a value does not break the table
    assert "failed: invalid (currency: expected a 3-letter code)" in markdown


def test_markdown_when_nothing_is_wrong() -> None:
    markdown = render_markdown(analyze([truth("inv-0001")], [predicted("inv-0001")]))

    assert "No document has an error." in markdown


def test_cli_writes_the_analysis(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    runs = tmp_path / "runs.jsonl"
    runs.write_text(predicted("inv-0001", supplier_tax_id="X").model_dump_json() + "\n")
    out = tmp_path / "analysis.md"

    assert main(["--dataset", "v1", "--predictions", str(runs), "--out", str(out)]) == 0

    markdown = out.read_text()
    assert "149 documents have no prediction (counted as failed, not listed below)." in markdown
    assert "### Worst 1 documents" in markdown  # only the one that was predicted
    assert "supplier_tax_id wrong" in markdown
    assert f"wrote {out}" in capsys.readouterr().out
