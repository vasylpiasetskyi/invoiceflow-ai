from datetime import date
from decimal import Decimal
from pathlib import Path
from types import ModuleType

import pytest
from reportlab.pdfbase.pdfmetrics import stringWidth

from evals.dataset import generate as generate_module
from evals.dataset.generate import _CATALOG, Dataset, SelfCheckError, generate, write_dataset
from evals.dataset.layouts import classic, compact, european, modern, render_pdf
from evals.dataset.layouts.common import ENGLISH_LONG, ENGLISH_US, EUROPEAN, Locale
from evals.dataset.models import BUYER, LAYOUTS, DocumentTruth, Layout, Supplier
from evals.dataset.selfcheck import missing_snippets, page_count, pdf_text
from invoiceflow.extraction.schema import LineItem


@pytest.fixture(scope="module")
def dataset() -> Dataset:
    return generate(seed=11, count=60)


def sample(dataset: Dataset, layout: Layout) -> tuple[DocumentTruth, Supplier]:
    doc = next(d for d in dataset.documents if d.layout == layout and not d.problems)
    supplier = next(s for s in dataset.suppliers if s.supplier_id == doc.supplier_id)
    return doc, supplier


def with_lines(doc: DocumentTruth, count: int) -> DocumentTruth:
    lines = [
        LineItem(
            description=f"Test item number {i}",
            quantity=Decimal(i),
            unit_price=Decimal("12.50"),
            amount=Decimal("12.50") * i,
        )
        for i in range(1, count + 1)
    ]
    return doc.model_copy(update={"invoice": doc.invoice.model_copy(update={"line_items": lines})})


@pytest.mark.parametrize("layout", LAYOUTS)
@pytest.mark.parametrize("line_count", [1, 15])
def test_layout_shows_every_truth_value(dataset: Dataset, layout: Layout, line_count: int) -> None:
    doc, supplier = sample(dataset, layout)
    doc = with_lines(doc, line_count)

    pdf = render_pdf(doc, supplier)

    assert pdf.startswith(b"%PDF-")
    assert missing_snippets(pdf, doc) == []


@pytest.mark.parametrize("layout", LAYOUTS)
def test_long_invoice_flows_onto_more_pages(dataset: Dataset, layout: Layout) -> None:
    doc, supplier = sample(dataset, layout)
    doc = with_lines(doc, 60)

    pdf = render_pdf(doc, supplier)

    assert page_count(pdf) >= 2
    assert missing_snippets(pdf, doc) == []


@pytest.mark.parametrize("layout", LAYOUTS)
def test_same_input_gives_same_bytes(dataset: Dataset, layout: Layout) -> None:
    doc, supplier = sample(dataset, layout)

    assert render_pdf(doc, supplier) == render_pdf(doc, supplier)


@pytest.mark.parametrize("layout", LAYOUTS)
@pytest.mark.parametrize("field", ["po_number", "supplier_tax_id", "invoice_number"])
def test_missing_field_is_not_printed(dataset: Dataset, layout: Layout, field: str) -> None:
    doc, supplier = sample(dataset, layout)
    value = getattr(doc.invoice, field)
    assert value
    doc = doc.model_copy(update={"invoice": doc.invoice.model_copy(update={field: None})})

    text = pdf_text(render_pdf(doc, supplier))

    assert value not in text
    assert missing_snippets(render_pdf(doc, supplier), doc) == []


@pytest.mark.parametrize("layout", LAYOUTS)
def test_buyer_is_printed_as_a_distractor(dataset: Dataset, layout: Layout) -> None:
    doc, supplier = sample(dataset, layout)

    assert BUYER.name in pdf_text(render_pdf(doc, supplier))


def test_selfcheck_catches_a_value_that_is_not_printed(dataset: Dataset) -> None:
    doc, supplier = sample(dataset, "classic")
    pdf = render_pdf(doc, supplier)
    wrong_total = doc.invoice.model_copy(update={"total": Decimal("123456.78")})

    missing = missing_snippets(pdf, doc.model_copy(update={"invoice": wrong_total}))

    assert missing == [("123,456.78",)]


def test_selfcheck_needs_a_line_item_as_one_run(dataset: Dataset) -> None:
    doc, supplier = sample(dataset, "modern")
    doc = with_lines(doc, 3)
    pdf = render_pdf(doc, supplier)
    first, second = doc.invoice.line_items[:2]
    # Every value is printed somewhere, but not together in one row.
    swapped = first.model_copy(update={"amount": second.amount})
    lines = [swapped, *doc.invoice.line_items[1:]]
    tampered = doc.model_copy(
        update={"invoice": doc.invoice.model_copy(update={"line_items": lines})}
    )

    assert len(missing_snippets(pdf, tampered)) == 1


def test_european_layout_may_print_only_the_symbol(dataset: Dataset) -> None:
    doc, supplier = sample(dataset, "european")

    text = pdf_text(render_pdf(doc, supplier))

    assert "€" in text
    assert "EUR" not in text


def test_write_dataset_writes_pdf_and_truth(tmp_path: Path) -> None:
    write_dataset(generate(seed=3, count=8), tmp_path / "ds")

    documents = tmp_path / "ds" / "documents"
    assert len(list(documents.glob("*.pdf"))) == 8
    assert len(list(documents.glob("*.json"))) == 8


def test_failed_selfcheck_writes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, dataset: Dataset
) -> None:
    doc, supplier = sample(dataset, "classic")
    other = with_lines(doc, 1)
    blank = render_pdf(other, supplier)  # a valid PDF that shows the wrong lines
    monkeypatch.setattr(generate_module, "render_pdf", lambda _doc, _supplier: blank)

    with pytest.raises(SelfCheckError, match="does not show"):
        write_dataset(dataset, tmp_path / "ds")
    assert not (tmp_path / "ds").exists()


@pytest.mark.parametrize("module", [classic, modern, european, compact])
def test_longest_description_fits_its_column(module: ModuleType) -> None:
    # Descriptions are not wrapped, so one that is too wide would overlap the next column.
    descriptions = [item.description for items in _CATALOG.values() for item in items]
    widest = max(
        stringWidth(f"{d}, DN 99999", "Helvetica", module.TABLE_FONT_SIZE) for d in descriptions
    )

    assert widest <= module.DESCRIPTION_ROOM


@pytest.mark.parametrize(
    ("locale", "expected"),
    [
        (ENGLISH_LONG, ("1,234,567.50", "7.5", "14 March 2026", "8.875")),
        (ENGLISH_US, ("1,234,567.50", "7.5", "Mar 14, 2026", "8.875")),
        (EUROPEAN, ("1.234.567,50", "7,5", "14.03.2026", "8,875")),
    ],
)
def test_locale_formats(locale: Locale, expected: tuple[str, str, str, str]) -> None:
    formatted = (
        locale.amount(Decimal("1234567.5")),
        locale.quantity(Decimal("7.5")),
        locale.date(date(2026, 3, 14)),
        locale.rate(Decimal("8.875")),
    )

    assert formatted == expected


def test_rate_drops_trailing_zeros() -> None:
    assert ENGLISH_LONG.rate(Decimal("20")) == "20"
    assert EUROPEAN.rate(Decimal("13.50")) == "13,5"
