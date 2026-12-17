import io
import re

import pytest
from pypdf import PdfWriter
from reportlab.lib.pagesizes import A4
from reportlab.pdfgen.canvas import Canvas

from evals.dataset.build import DATASETS
from evals.dataset.models import DocumentTruth
from evals.dataset.selfcheck import expected_snippets
from invoiceflow.extraction.pdf_text import (
    NotAPdfError,
    NoTextLayerError,
    UnreadablePdfError,
    clean_page,
    extract_pdf_text,
)

DOCUMENTS = DATASETS / "v1" / "documents"
TRUTHS = [
    DocumentTruth.model_validate_json(p.read_text()) for p in sorted(DOCUMENTS.glob("*.json"))
]


def text_of(doc_id: str) -> str:
    return extract_pdf_text((DOCUMENTS / f"{doc_id}.pdf").read_bytes()).text


def squeeze(value: str) -> str:
    return re.sub(r"\s+", "", value)


def one_per_layout() -> list[DocumentTruth]:
    seen: dict[str, DocumentTruth] = {}
    for truth in TRUTHS:
        seen.setdefault(truth.layout, truth)
    return list(seen.values())


@pytest.mark.parametrize("truth", one_per_layout(), ids=lambda t: t.layout)
def test_text_contains_every_truth_value(truth: DocumentTruth) -> None:
    text = squeeze(text_of(truth.doc_id))

    missing = [
        snippet
        for snippet in expected_snippets(truth)
        if not any(squeeze(form) in text for form in snippet)
    ]
    assert missing == []


@pytest.mark.parametrize("truth", one_per_layout(), ids=lambda t: t.layout)
def test_a_table_row_stays_on_one_line(truth: DocumentTruth) -> None:
    line = truth.invoice.line_items[0]
    lines = text_of(truth.doc_id).splitlines()

    assert any(line.description in text_line and "   " in text_line for text_line in lines)


def test_two_page_invoice_keeps_page_order() -> None:
    reader_text = {t.doc_id: text_of(t.doc_id) for t in TRUTHS if len(t.invoice.line_items) > 25}
    doc_id, text = next((d, t) for d, t in reader_text.items() if "--- page 2 ---" in t)
    truth = next(t for t in TRUTHS if t.doc_id == doc_id)

    page_two = text.index("--- page 2 ---")
    first, last = truth.invoice.line_items[0], truth.invoice.line_items[-1]
    assert text.index(first.description) < page_two < text.index(last.description)


def test_long_space_runs_are_shortened() -> None:
    assert clean_page("Total" + " " * 40 + "12.00   \n\n\n\nPage 1") == "Total   12.00\n\nPage 1"


def test_not_a_pdf() -> None:
    with pytest.raises(NotAPdfError):
        extract_pdf_text(b"PK\x03\x04 a zip file")


def test_broken_pdf() -> None:
    with pytest.raises(UnreadablePdfError):
        extract_pdf_text(b"%PDF-1.7\nthis is not really a pdf")


def test_image_only_pdf_has_no_text_layer() -> None:
    buffer = io.BytesIO()
    canvas = Canvas(buffer, pagesize=A4)
    canvas.rect(100, 100, 200, 100, fill=1)  # a shape, like a scan: no text
    canvas.showPage()
    canvas.save()

    with pytest.raises(NoTextLayerError, match="OCR"):
        extract_pdf_text(buffer.getvalue())


def test_encrypted_pdf() -> None:
    writer = PdfWriter(clone_from=io.BytesIO((DOCUMENTS / "inv-0001.pdf").read_bytes()))
    writer.encrypt("secret")
    buffer = io.BytesIO()
    writer.write(buffer)

    with pytest.raises(UnreadablePdfError, match="encrypted"):
        extract_pdf_text(buffer.getvalue())
