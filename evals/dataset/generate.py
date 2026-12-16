"""Generate the synthetic invoice dataset (PDFs and ground truth) from a seed.

Everything is invented: supplier names are built from made-up words, tax IDs are
random digits in a plausible format, and all amounts are computed here. The same
seed and count always give the same dataset.

    uv run python -m evals.dataset.generate --seed 1 --count 150 --out evals/dataset/v1
"""

import argparse
import math
import random
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

from pydantic import TypeAdapter

from evals.dataset.layouts import render_pdf
from evals.dataset.models import (
    LAYOUTS,
    Address,
    DocumentTruth,
    Layout,
    Problem,
    ProblemKind,
    PurchaseOrder,
    PurchaseOrderLine,
    Supplier,
)
from evals.dataset.selfcheck import missing_snippets
from invoiceflow.extraction.normalize import round_money
from invoiceflow.extraction.schema import Invoice, LineItem

DEFAULT_PROBLEM_SHARE = 0.2
MISSABLE_FIELDS = ("invoice_number", "invoice_date", "due_date", "po_number", "supplier_tax_id")


@dataclass(frozen=True)
class _Country:
    name: str
    currency: str
    tax_rates: tuple[Decimal, ...]
    legal_suffix: str
    cities: tuple[str, ...]


_COUNTRIES = {
    "GB": _Country(
        "United Kingdom", "GBP", (Decimal(20),), "Ltd", ("Ambleford", "Crowhurst", "Pellmouth")
    ),
    "US": _Country(
        "United States",
        "USD",
        (Decimal(0), Decimal("6.25"), Decimal("8.875")),
        "Inc.",
        ("Millbrook Falls", "Carver Springs", "Danforth"),
    ),
    "IE": _Country(
        "Ireland", "EUR", (Decimal(23), Decimal("13.5")), "Limited", ("Ballykeen", "Rossmara")
    ),
    "DE": _Country(
        "Germany", "EUR", (Decimal(19), Decimal(7)), "GmbH", ("Altenwerth", "Kaltenbruck")
    ),
    "NL": _Country(
        "Netherlands", "EUR", (Decimal(21), Decimal(9)), "B.V.", ("Veldhoven-Oost", "Marrum")
    ),
}

# One supplier per entry; the order fixes the dataset's country mix.
_SUPPLIER_COUNTRIES = ("GB", "GB", "GB", "US", "US", "US", "IE", "IE", "DE", "DE", "NL", "NL")
_NAME_STEMS = (
    "Quellmark",
    "Tarnwick",
    "Velloway",
    "Draymoor",
    "Corrisand",
    "Fenwold",
    "Halbrook",
    "Marrowgate",
    "Pellidor",
    "Sorrelby",
    "Thistlecombe",
    "Wrenfield",
)
_STREETS = ("Mill Lane", "Harbour Road", "Station Street", "Orchard Way", "Quarry Road")
_PAYMENT_TERMS_DAYS = (14, 30, 45, 60)
_INVOICE_NUMBER_FORMATS = ("INV-{year}-{n:04d}", "{year}/{n:04d}", "A{n:06d}", "SI-{n:05d}", "{n}")
_LINE_COUNT_WEIGHTS = (8, 10, 10, 9, 8, 7, 6, 5, 4, 3, 3, 2, 2, 2, 2)  # 1 to 15 lines
MAX_LINES = len(_LINE_COUNT_WEIGHTS)
# Long invoices: monthly statements with one line per delivery note, often over two pages.
LONG_SHARE = 0.05
LONG_LINES = (25, 40)
_FIRST_INVOICE_DATE = date(2026, 1, 5)
_INVOICE_DATE_SPAN_DAYS = 170


@dataclass(frozen=True)
class _Item:
    description: str
    price_low: int
    price_high: int
    qty_low: int
    qty_high: int
    hours: bool = False  # quantity in half hours instead of whole units


def _variants(base: str, variants: Sequence[str], *rest: int, hours: bool = False) -> list[_Item]:
    low, high, qty_low, qty_high = rest
    return [_Item(f"{base}, {v}", low, high, qty_low, qty_high, hours) for v in variants]


_CATALOG: dict[str, list[_Item]] = {
    "Office Supplies": [
        *_variants("Copy paper A4, box of 5 reams", ("white", "recycled"), 18, 35, 1, 40),
        *_variants("Toner cartridge", ("black", "cyan", "magenta", "yellow"), 45, 120, 1, 10),
        *_variants("Ballpoint pens, pack of 50", ("blue", "black"), 6, 15, 1, 20),
        *_variants("Archive boxes, pack of 10", ("A4", "A3"), 12, 25, 1, 30),
        *_variants("Sticky notes, pack of 12", ("yellow", "assorted"), 5, 11, 1, 25),
        *_variants("Whiteboard markers, set of 4", ("fine", "broad"), 4, 9, 1, 30),
        *_variants("Desk organiser", ("mesh", "bamboo"), 9, 30, 1, 15),
    ],
    "IT Equipment": [
        *_variants("Monitor 27 inch", ("QHD", "4K"), 180, 420, 1, 12),
        *_variants("USB-C docking station", ("single display", "dual display"), 90, 260, 1, 12),
        *_variants("Keyboard and mouse set", ("wired", "wireless"), 35, 90, 1, 20),
        *_variants("Laptop stand", ("fixed", "adjustable"), 25, 70, 1, 20),
        *_variants("Network switch", ("8 ports", "24 ports", "48 ports"), 60, 480, 1, 4),
        *_variants("Patch cable Cat6", ("1 m", "2 m", "5 m"), 3, 12, 5, 100),
        *_variants("Headset", ("mono", "stereo"), 40, 150, 1, 15),
    ],
    "Logistics": [
        *_variants("Pallet transport", ("regional", "national"), 85, 240, 1, 20),
        *_variants("Courier delivery", ("same day", "next day", "economy"), 12, 90, 1, 30),
        *_variants("Warehouse storage per pallet-week", ("ambient", "chilled"), 4, 12, 10, 200),
        *_variants("Handling fee", ("inbound", "outbound"), 2, 6, 10, 300),
        *_variants(
            "Packaging materials", ("cartons", "stretch film", "pallet wrap"), 20, 90, 1, 10
        ),
        *_variants("Customs clearance", ("import", "export"), 40, 120, 1, 5),
        *_variants("Fuel surcharge", ("month-end",), 15, 60, 1, 1),
    ],
    "Cleaning": [
        *_variants("Office cleaning, hours", ("weekday", "weekend"), 22, 45, 4, 80, hours=True),
        *_variants("Window cleaning", ("interior", "exterior"), 120, 400, 1, 2),
        *_variants("Waste collection per bin", ("general", "recycling", "glass"), 15, 40, 1, 20),
        *_variants("Hand soap refill 5 l", ("unscented", "citrus"), 9, 20, 1, 30),
        *_variants("Paper towels, case", ("single fold", "roll"), 18, 40, 1, 25),
        *_variants("Carpet deep clean per room", ("small", "large"), 60, 180, 1, 10),
        *_variants("Floor polishing, hours", ("standard", "high gloss"), 30, 55, 2, 16, hours=True),
    ],
    "Consulting": [
        *_variants(
            "Consulting, hours", ("senior", "junior", "principal"), 55, 220, 2, 60, hours=True
        ),
        *_variants("Workshop facilitation, days", ("on site", "remote"), 600, 1400, 1, 5),
        *_variants("Process review report", ("draft", "final"), 300, 1200, 1, 1),
        *_variants("Travel expenses", ("rail", "hotel", "flights"), 50, 400, 1, 3),
        *_variants("Training session", ("half day", "full day"), 450, 1600, 1, 4),
        *_variants("Project management, hours", ("standard",), 70, 140, 2, 40, hours=True),
        *_variants("Requirements workshop", ("kick-off", "follow-up"), 500, 900, 1, 1),
    ],
}


@dataclass(frozen=True)
class Dataset:
    seed: int
    suppliers: list[Supplier]
    purchase_orders: list[PurchaseOrder]
    documents: list[DocumentTruth]


@dataclass
class _SupplierProfile:
    supplier: Supplier
    layout: Layout
    category: str
    tax_rates: tuple[Decimal, ...]
    payment_terms_days: int
    number_format: str
    next_number: int

    def take_invoice_number(self, year: int) -> str:
        number = self.number_format.format(year=year, n=self.next_number)
        self.next_number += 1
        return number


@dataclass
class _State:
    rng: random.Random
    profiles: list[_SupplierProfile]
    purchase_orders: list[PurchaseOrder] = field(default_factory=list)
    documents: list[DocumentTruth] = field(default_factory=list)
    next_po: int = 0


def generate(seed: int, count: int, problem_share: float = DEFAULT_PROBLEM_SHARE) -> Dataset:
    """Build the whole dataset in memory. No randomness outside `random.Random(seed)`."""
    if count < 1:
        raise ValueError("count must be at least 1")
    rng = random.Random(seed)  # noqa: S311 - a reproducible dataset, not security
    state = _State(rng=rng, profiles=_make_suppliers(rng))
    state.next_po = rng.randint(1000, 9000)

    plan = _plan_problems(rng, count, problem_share)
    # A duplicate copies its original, so only new documents are picked to be long.
    candidates = [i for i, kind in enumerate(plan) if kind is not ProblemKind.DUPLICATE]
    long_documents = set(rng.sample(candidates, min(round(count * LONG_SHARE), len(candidates))))

    for index, kind in enumerate(plan):
        doc_id = f"inv-{index + 1:04d}"
        if kind is ProblemKind.DUPLICATE:
            state.documents.append(_duplicate(state, doc_id))
        else:
            long = index in long_documents
            state.documents.append(_new_document(state, doc_id, kind, long=long))

    return Dataset(
        seed=seed,
        suppliers=[profile.supplier for profile in state.profiles],
        purchase_orders=state.purchase_orders,
        documents=state.documents,
    )


def _plan_problems(rng: random.Random, count: int, share: float) -> list[ProblemKind | None]:
    """Decide which documents get which problem: exactly round(count * share), spread evenly."""
    kinds = list(ProblemKind)
    problem_count = round(count * share)
    plan: list[ProblemKind | None] = [kinds[i % len(kinds)] for i in range(problem_count)]
    plan += [None] * (count - problem_count)
    rng.shuffle(plan)
    # A duplicate copies an earlier clean document, so the first document must be clean.
    if plan[0] is not None and None in plan:
        first_clean = plan.index(None)
        plan[0], plan[first_clean] = None, plan[0]
    if plan[0] is not None:
        raise ValueError("problem share leaves no clean document")
    return plan


def _make_suppliers(rng: random.Random) -> list[_SupplierProfile]:
    stems = list(_NAME_STEMS)
    rng.shuffle(stems)
    categories = list(_CATALOG)
    other_layouts: tuple[Layout, ...] = ("classic", "modern", "compact")
    profiles = []
    for index, (code, stem) in enumerate(zip(_SUPPLIER_COUNTRIES, stems, strict=True)):
        country = _COUNTRIES[code]
        category = categories[index % len(categories)]
        supplier = Supplier(
            supplier_id=f"sup-{index + 1:02d}",
            name=f"{stem} {category} {country.legal_suffix}",
            tax_id=_tax_id(rng, code),
            currency=country.currency,
            address=Address(
                street=f"{rng.randint(1, 180)} {rng.choice(_STREETS)}",
                city=rng.choice(country.cities),
                postcode=f"{rng.randint(10000, 99999)}",
                country=country.name,
            ),
        )
        layout: Layout = "european" if code in {"DE", "NL"} else other_layouts[index % 3]
        profiles.append(
            _SupplierProfile(
                supplier=supplier,
                layout=layout,
                category=category,
                tax_rates=country.tax_rates,
                payment_terms_days=rng.choice(_PAYMENT_TERMS_DAYS),
                number_format=rng.choice(_INVOICE_NUMBER_FORMATS),
                next_number=rng.randint(100, 5000),
            )
        )
    return profiles


def _tax_id(rng: random.Random, country_code: str) -> str:
    def digits(n: int) -> str:
        return "".join(str(rng.randint(0, 9)) for _ in range(n))

    if country_code == "US":
        return f"{digits(2)}-{digits(7)}"
    if country_code == "NL":
        return f"NL{digits(9)}B{digits(2)}"
    if country_code == "IE":
        return f"IE{digits(7)}{rng.choice('ABCDEFGHW')}"
    return f"{country_code}{digits(9)}"


def _new_document(
    state: _State, doc_id: str, kind: ProblemKind | None, *, long: bool = False
) -> DocumentTruth:
    rng = state.rng
    # Layout first, so every layout gets about the same share of documents.
    layout = rng.choice(LAYOUTS)
    profile = rng.choice([p for p in state.profiles if p.layout == layout])
    invoice_date = _FIRST_INVOICE_DATE + timedelta(days=rng.randint(0, _INVOICE_DATE_SPAN_DAYS))
    po = _make_purchase_order(state, profile, invoice_date, long=long)
    tax_rate = rng.choice(profile.tax_rates)
    lines = [
        LineItem(
            description=line.description,
            quantity=line.quantity,
            unit_price=line.unit_price,
            amount=round_money(line.quantity * line.unit_price),
        )
        for line in po.lines
    ]
    invoice = _with_totals(
        Invoice(
            supplier_name=profile.supplier.name,
            supplier_tax_id=profile.supplier.tax_id,
            invoice_number=profile.take_invoice_number(invoice_date.year),
            invoice_date=invoice_date,
            due_date=invoice_date + timedelta(days=profile.payment_terms_days),
            currency=profile.supplier.currency,
            po_number=po.po_number,
        ),
        lines,
        tax_rate,
    )

    problems: list[Problem] = []
    if kind is ProblemKind.WRONG_TOTAL:
        invoice, problem = _inject_wrong_total(rng, invoice, tax_rate)
        problems.append(problem)
    elif kind is ProblemKind.PO_MISMATCH:
        invoice, problem = _inject_po_mismatch(state, profile, invoice, tax_rate)
        problems.append(problem)
    elif kind is ProblemKind.MISSING_FIELD:
        missing = rng.choice(MISSABLE_FIELDS)
        invoice = invoice.model_copy(update={missing: None})
        problems.append(Problem(kind=kind, detail=f"{missing} is not on the document"))

    return DocumentTruth(
        doc_id=doc_id,
        layout=profile.layout,
        supplier_id=profile.supplier.supplier_id,
        tax_rate=tax_rate,
        invoice=invoice,
        problems=problems,
    )


def _make_purchase_order(
    state: _State, profile: _SupplierProfile, invoice_date: date, *, long: bool = False
) -> PurchaseOrder:
    rng = state.rng
    catalog = _CATALOG[profile.category]
    if long:
        # A statement: catalog items repeat, one line per delivery note, one price per item.
        first_note = rng.randint(10000, 89000)
        bases = rng.choices(catalog, k=rng.randint(*LONG_LINES))
        prices = {base: _unit_price(rng, base) for base in dict.fromkeys(bases)}
        priced = [
            (replace(base, description=f"{base.description}, DN {first_note + n}"), prices[base])
            for n, base in enumerate(bases)
        ]
    else:
        line_count = rng.choices(range(1, MAX_LINES + 1), weights=_LINE_COUNT_WEIGHTS)[0]
        priced = [(item, _unit_price(rng, item)) for item in rng.sample(catalog, line_count)]
    po = PurchaseOrder(
        po_number=f"PO-{invoice_date.year}-{state.next_po:05d}",
        supplier_id=profile.supplier.supplier_id,
        order_date=invoice_date - timedelta(days=rng.randint(3, 30)),
        currency=profile.supplier.currency,
        lines=[
            PurchaseOrderLine(
                description=item.description, quantity=_quantity(rng, item), unit_price=price
            )
            for item, price in priced
        ],
    )
    state.next_po += 1
    state.purchase_orders.append(po)
    return po


def _unit_price(rng: random.Random, item: _Item) -> Decimal:
    return Decimal(rng.randint(item.price_low * 100, item.price_high * 100)).scaleb(-2)


def _quantity(rng: random.Random, item: _Item) -> Decimal:
    if item.hours:
        return Decimal(rng.randint(item.qty_low * 2, item.qty_high * 2)) / 2
    return Decimal(rng.randint(item.qty_low, item.qty_high))


def _with_totals(invoice: Invoice, lines: list[LineItem], tax_rate: Decimal) -> Invoice:
    """Set lines, subtotal, tax and total so that they add up."""
    subtotal = sum((line.amount or Decimal(0) for line in lines), Decimal("0.00"))
    tax = round_money(subtotal * tax_rate / 100)
    return invoice.model_copy(
        update={"line_items": lines, "subtotal": subtotal, "tax": tax, "total": subtotal + tax}
    )


def _inject_wrong_total(
    rng: random.Random, invoice: Invoice, tax_rate: Decimal
) -> tuple[Invoice, Problem]:
    lines = invoice.line_items
    if len(lines) >= 2 and rng.random() < 0.5:
        # The last line was left out of the subtotal; tax and total follow the wrong subtotal.
        subtotal = _known(invoice.subtotal) - _known(lines[-1].amount)
        tax = round_money(subtotal * tax_rate / 100)
        wrong = invoice.model_copy(
            update={"subtotal": subtotal, "tax": tax, "total": subtotal + tax}
        )
        detail = f"subtotal {subtotal} is not the sum of the lines {invoice.subtotal}"
    else:
        delta = rng.choice((Decimal("0.10"), Decimal("1.00"), Decimal("10.00"), Decimal("100.00")))
        total = _known(invoice.total) + delta
        wrong = invoice.model_copy(update={"total": total})
        detail = f"total {total} is not subtotal + tax {invoice.total}"
    return wrong, Problem(kind=ProblemKind.WRONG_TOTAL, detail=detail)


def _inject_po_mismatch(
    state: _State, profile: _SupplierProfile, invoice: Invoice, tax_rate: Decimal
) -> tuple[Invoice, Problem]:
    rng = state.rng
    kind = ProblemKind.PO_MISMATCH
    other_pos = [
        po for po in state.purchase_orders if po.supplier_id != profile.supplier.supplier_id
    ]
    variant = rng.choice(("price", "quantity", "supplier"))
    if variant == "supplier" and other_pos:
        other = rng.choice(other_pos)
        detail = f"{other.po_number} belongs to supplier {other.supplier_id}"
        return invoice.model_copy(update={"po_number": other.po_number}), Problem(
            kind=kind, detail=detail
        )

    lines = list(invoice.line_items)
    index = rng.randrange(len(lines))
    line = lines[index]
    po_quantity, po_price = _known(line.quantity), _known(line.unit_price)
    quantity, unit_price = po_quantity, po_price
    if variant == "quantity":
        # At least 20% more, and at least one more unit.
        quantity = po_quantity + max(Decimal(1), Decimal(math.ceil(po_quantity / 5)))
        detail = f"line {index + 1} quantity {quantity}, PO says {po_quantity}"
    else:
        unit_price = round_money(po_price * rng.choice((Decimal("1.10"), Decimal("1.25"))))
        detail = f"line {index + 1} unit price {unit_price}, PO says {po_price}"
    lines[index] = line.model_copy(
        update={
            "quantity": quantity,
            "unit_price": unit_price,
            "amount": round_money(quantity * unit_price),
        }
    )
    return _with_totals(invoice, lines, tax_rate), Problem(kind=kind, detail=detail)


def _known(value: Decimal | None) -> Decimal:
    """Values the generator itself set; None here is a generator bug."""
    if value is None:
        raise ValueError("generator bug: expected a value")
    return value


def _duplicate(state: _State, doc_id: str) -> DocumentTruth:
    clean = [doc for doc in state.documents if not doc.problems]
    original = state.rng.choice(clean)
    return original.model_copy(
        update={
            "doc_id": doc_id,
            "problems": [
                Problem(
                    kind=ProblemKind.DUPLICATE,
                    detail=f"same supplier and invoice number as {original.doc_id}",
                )
            ],
        }
    )


class SelfCheckError(RuntimeError):
    """A rendered PDF does not show its ground truth: a generator or layout bug."""


def render_documents(dataset: Dataset) -> dict[str, bytes]:
    """Render every document and self-check it. Raises before anything is written."""
    suppliers = {supplier.supplier_id: supplier for supplier in dataset.suppliers}
    pdfs = {}
    for document in dataset.documents:
        pdf = render_pdf(document, suppliers[document.supplier_id])
        missing = missing_snippets(pdf, document)
        if missing:
            raise SelfCheckError(f"{document.doc_id} ({document.layout}) does not show: {missing}")
        pdfs[document.doc_id] = pdf
    return pdfs


def write_dataset(dataset: Dataset, out_dir: Path) -> None:
    """Write master data, and a PDF and a truth file per document.

    Refuses a non-empty folder. All PDFs are rendered and self-checked first, so a
    failing check leaves nothing half-written.
    """
    if out_dir.exists() and any(out_dir.iterdir()):
        raise FileExistsError(f"{out_dir} is not empty; a new dataset needs a new folder")
    pdfs = render_documents(dataset)
    (out_dir / "documents").mkdir(parents=True, exist_ok=True)
    _write_json(
        out_dir / "suppliers.json",
        TypeAdapter(list[Supplier]).dump_json(dataset.suppliers, indent=2),
    )
    _write_json(
        out_dir / "purchase_orders.json",
        TypeAdapter(list[PurchaseOrder]).dump_json(dataset.purchase_orders, indent=2),
    )
    for document in dataset.documents:
        (out_dir / "documents" / f"{document.doc_id}.pdf").write_bytes(pdfs[document.doc_id])
        _write_json(
            out_dir / "documents" / f"{document.doc_id}.json",
            document.model_dump_json(indent=2).encode(),
        )


def _write_json(path: Path, content: bytes) -> None:
    path.write_bytes(content + b"\n")


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Generate the synthetic invoice dataset.")
    parser.add_argument("--seed", type=int, required=True)
    parser.add_argument("--count", type=int, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)

    dataset = generate(seed=args.seed, count=args.count)
    write_dataset(dataset, args.out)
    print(f"wrote {len(dataset.documents)} documents to {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
