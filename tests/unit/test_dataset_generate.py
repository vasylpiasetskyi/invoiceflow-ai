from collections import Counter
from decimal import Decimal
from pathlib import Path

import pytest

from evals.dataset.generate import (
    _CATALOG,
    LONG_LINES,
    LONG_SHARE,
    MAX_LINES,
    MISSABLE_FIELDS,
    Dataset,
    generate,
    main,
    write_dataset,
)
from evals.dataset.models import DocumentTruth, ProblemKind
from invoiceflow.extraction.normalize import round_money

SEED = 7
COUNT = 150


@pytest.fixture(scope="module")
def dataset() -> Dataset:
    return generate(seed=SEED, count=COUNT)


def clean_documents(dataset: Dataset) -> list[DocumentTruth]:
    return [doc for doc in dataset.documents if not doc.problems]


def with_problem(dataset: Dataset, kind: ProblemKind) -> list[DocumentTruth]:
    return [doc for doc in dataset.documents if doc.problems and doc.problems[0].kind is kind]


@pytest.mark.parametrize("category", sorted(_CATALOG))
def test_catalog_has_enough_distinct_items_for_the_longest_invoice(category: str) -> None:
    descriptions = [item.description for item in _CATALOG[category]]

    assert len(set(descriptions)) == len(descriptions)
    assert len(descriptions) >= MAX_LINES


def test_same_seed_gives_identical_files(tmp_path: Path) -> None:
    write_dataset(generate(seed=SEED, count=40), tmp_path / "a")
    write_dataset(generate(seed=SEED, count=40), tmp_path / "b")

    files_a = sorted(p.relative_to(tmp_path / "a") for p in (tmp_path / "a").rglob("*.*"))
    files_b = sorted(p.relative_to(tmp_path / "b") for p in (tmp_path / "b").rglob("*.*"))
    assert files_a == files_b
    assert len(files_a) == 82  # 40 PDFs + 40 truth files + suppliers + purchase orders
    for relative in files_a:
        assert (tmp_path / "a" / relative).read_bytes() == (tmp_path / "b" / relative).read_bytes()


def test_different_seed_gives_different_data() -> None:
    assert generate(seed=1, count=20).documents != generate(seed=2, count=20).documents


def test_document_ids_are_unique_and_ordered(dataset: Dataset) -> None:
    ids = [doc.doc_id for doc in dataset.documents]

    assert ids == [f"inv-{i:04d}" for i in range(1, COUNT + 1)]


def test_clean_documents_add_up(dataset: Dataset) -> None:
    for doc in clean_documents(dataset):
        invoice = doc.invoice
        assert invoice.line_items, doc.doc_id
        for line in invoice.line_items:
            assert line.quantity is not None
            assert line.unit_price is not None
            assert line.amount == round_money(line.quantity * line.unit_price)
        assert invoice.subtotal == sum(line.amount or 0 for line in invoice.line_items)
        assert invoice.subtotal is not None
        assert invoice.tax is not None
        assert invoice.total == invoice.subtotal + invoice.tax


def test_clean_documents_match_their_purchase_order(dataset: Dataset) -> None:
    purchase_orders = {po.po_number: po for po in dataset.purchase_orders}

    for doc in clean_documents(dataset):
        po = purchase_orders[doc.invoice.po_number or ""]
        assert po.supplier_id == doc.supplier_id
        assert po.currency == doc.invoice.currency
        assert [(line.description, line.quantity, line.unit_price) for line in po.lines] == [
            (line.description, line.quantity, line.unit_price) for line in doc.invoice.line_items
        ]


def test_clean_documents_have_every_field(dataset: Dataset) -> None:
    for doc in clean_documents(dataset):
        missing = [name for name, value in doc.invoice if value is None]
        assert missing == [], doc.doc_id


def test_invoice_fields_follow_the_supplier(dataset: Dataset) -> None:
    suppliers = {supplier.supplier_id: supplier for supplier in dataset.suppliers}

    for doc in clean_documents(dataset):
        supplier = suppliers[doc.supplier_id]
        assert doc.invoice.supplier_name == supplier.name
        assert doc.invoice.supplier_tax_id == supplier.tax_id
        assert doc.invoice.currency == supplier.currency


def test_problem_share_and_spread(dataset: Dataset) -> None:
    with_problems = [doc for doc in dataset.documents if doc.problems]
    per_kind = Counter(doc.problems[0].kind for doc in with_problems)

    assert len(with_problems) == round(COUNT * 0.2)
    assert all(len(doc.problems) == 1 for doc in with_problems)
    assert set(per_kind) == set(ProblemKind)
    assert max(per_kind.values()) - min(per_kind.values()) <= 1


def test_wrong_total_does_not_add_up(dataset: Dataset) -> None:
    for doc in with_problem(dataset, ProblemKind.WRONG_TOTAL):
        invoice = doc.invoice
        lines_sum = sum(line.amount or Decimal(0) for line in invoice.line_items)
        assert invoice.subtotal is not None
        assert invoice.tax is not None
        assert invoice.subtotal != lines_sum or invoice.total != invoice.subtotal + invoice.tax


def test_po_mismatch_differs_from_the_purchase_order(dataset: Dataset) -> None:
    purchase_orders = {po.po_number: po for po in dataset.purchase_orders}

    documents = with_problem(dataset, ProblemKind.PO_MISMATCH)
    assert documents
    for doc in documents:
        po = purchase_orders[doc.invoice.po_number or ""]
        same_supplier = po.supplier_id == doc.supplier_id
        same_lines = [(line.quantity, line.unit_price) for line in po.lines] == [
            (line.quantity, line.unit_price) for line in doc.invoice.line_items
        ]
        assert not (same_supplier and same_lines), doc.doc_id
        # The mismatch is a PO problem only: the invoice itself still adds up.
        assert doc.invoice.subtotal == sum(line.amount or 0 for line in doc.invoice.line_items)


def test_po_mismatch_is_clearly_outside_tolerance(dataset: Dataset) -> None:
    purchase_orders = {po.po_number: po for po in dataset.purchase_orders}

    for doc in with_problem(dataset, ProblemKind.PO_MISMATCH):
        po = purchase_orders[doc.invoice.po_number or ""]
        if po.supplier_id != doc.supplier_id:
            continue
        for po_line, line in zip(po.lines, doc.invoice.line_items, strict=True):
            assert line.quantity is not None
            assert line.unit_price is not None
            assert line.quantity == po_line.quantity or line.quantity >= po_line.quantity * Decimal(
                "1.2"
            )
            assert line.unit_price == po_line.unit_price or line.unit_price >= (
                po_line.unit_price * Decimal("1.09")
            )


def test_duplicate_copies_an_earlier_clean_document(dataset: Dataset) -> None:
    by_id = {doc.doc_id: doc for doc in dataset.documents}

    documents = with_problem(dataset, ProblemKind.DUPLICATE)
    assert documents
    for doc in documents:
        original_id = doc.problems[0].detail.rsplit(" ", 1)[-1]
        original = by_id[original_id]
        assert original_id < doc.doc_id
        assert not original.problems
        assert doc.invoice == original.invoice
        assert doc.supplier_id == original.supplier_id


def test_missing_field_is_null_in_truth(dataset: Dataset) -> None:
    documents = with_problem(dataset, ProblemKind.MISSING_FIELD)
    assert documents
    for doc in documents:
        missing = [name for name, value in doc.invoice if value is None]
        assert len(missing) == 1
        assert missing[0] in MISSABLE_FIELDS
        assert missing[0] in doc.problems[0].detail


def test_variety(dataset: Dataset) -> None:
    line_counts = [len(doc.invoice.line_items) for doc in dataset.documents]

    assert {doc.layout for doc in dataset.documents} == {"classic", "modern", "european", "compact"}
    assert {doc.invoice.currency for doc in dataset.documents} >= {"EUR", "USD", "GBP"}
    assert min(line_counts) == 1
    assert max(line_counts) >= 12
    tax_rates = {
        (doc.invoice.tax or 0) / doc.invoice.subtotal
        for doc in clean_documents(dataset)
        if doc.invoice.subtotal
    }
    assert len({round(rate, 2) for rate in tax_rates}) >= 5


def test_layouts_are_balanced(dataset: Dataset) -> None:
    per_layout = Counter(doc.layout for doc in dataset.documents)

    assert all(0.15 * COUNT <= n <= 0.35 * COUNT for n in per_layout.values()), per_layout


def test_european_layout_is_used_only_for_euro_suppliers(dataset: Dataset) -> None:
    for doc in dataset.documents:
        if doc.layout == "european":
            assert doc.invoice.currency in {"EUR", None}


def test_long_invoices(dataset: Dataset) -> None:
    low, high = LONG_LINES
    long_docs = [doc for doc in dataset.documents if len(doc.invoice.line_items) > MAX_LINES]
    originals = [
        doc for doc in long_docs if not doc.problems or doc.problems[0].kind != "duplicate"
    ]

    assert len(originals) == round(COUNT * LONG_SHARE)
    for doc in long_docs:
        assert low <= len(doc.invoice.line_items) <= high
        descriptions = [line.description for line in doc.invoice.line_items]
        assert len(set(descriptions)) == len(descriptions), doc.doc_id
        if doc.problems:
            continue  # a PO mismatch may change one price on purpose
        price_per_item: dict[str, set[Decimal | None]] = {}
        for line in doc.invoice.line_items:
            item = line.description.rsplit(", DN ", 1)[0]
            price_per_item.setdefault(item, set()).add(line.unit_price)
        assert all(len(prices) == 1 for prices in price_per_item.values()), doc.doc_id


def test_write_refuses_a_non_empty_folder(tmp_path: Path) -> None:
    (tmp_path / "existing.txt").write_text("keep me")

    with pytest.raises(FileExistsError):
        write_dataset(generate(seed=SEED, count=5), tmp_path)


def test_rejects_bad_count() -> None:
    with pytest.raises(ValueError, match="count"):
        generate(seed=SEED, count=0)


def test_cli_writes_the_dataset(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    out = tmp_path / "v0"

    assert main(["--seed", "3", "--count", "10", "--out", str(out)]) == 0

    assert len(list((out / "documents").glob("*.json"))) == 10
    assert (out / "suppliers.json").is_file()
    assert (out / "purchase_orders.json").is_file()
    assert "wrote 10 documents" in capsys.readouterr().out
