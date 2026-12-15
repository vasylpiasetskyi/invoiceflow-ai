"""Compact layout: small type, one-line meta, dense grid table, totals on one line."""

from reportlab.lib.units import mm
from reportlab.platypus import Flowable, Spacer

from evals.dataset.layouts.common import (
    CONTENT_WIDTH,
    ENGLISH_US,
    MUTED,
    RULE,
    address_lines,
    build_pdf,
    currency,
    maybe,
    para,
    plain_table,
    present,
    tax_labels,
    text,
)
from evals.dataset.models import BUYER, DocumentTruth, Supplier

LOCALE = ENGLISH_US
SIZE = 7.5
# Line descriptions are not wrapped: tests check the longest one fits in this space.
DESCRIPTION_WIDTH = CONTENT_WIDTH - 60 * mm
DESCRIPTION_ROOM = DESCRIPTION_WIDTH - 2 * 2
TABLE_FONT_SIZE = SIZE


def render(doc: DocumentTruth, supplier: Supplier) -> bytes:
    invoice = doc.invoice
    loc = LOCALE
    code, _ = currency(doc)
    tax_label, tax_id_label = tax_labels(doc)

    name_line = f"<b>{text(invoice.supplier_name or '')}</b>"
    if invoice.supplier_tax_id:
        name_line += f" - {tax_id_label} {text(invoice.supplier_tax_id)}"

    meta = present(
        [
            ("Invoice", invoice.invoice_number),
            ("Date", maybe(invoice.invoice_date, loc.date)),
            ("Due", maybe(invoice.due_date, loc.date)),
            ("PO", invoice.po_number),
            ("Currency", code),
        ]
    )
    meta_line = " | ".join(f"<b>{label}</b> {text(value)}" for label, value in meta)

    rows: list[list[object]] = [["Description", "Qty", "Price", "Amount"]]
    for line in invoice.line_items:
        rows.append(
            [
                line.description,
                maybe(line.quantity, loc.quantity) or "",
                maybe(line.unit_price, loc.amount) or "",
                maybe(line.amount, loc.amount) or "",
            ]
        )
    lines = plain_table(
        rows,
        [DESCRIPTION_WIDTH, 14 * mm, 22 * mm, 24 * mm],
        [
            ("FONT", (0, 0), (-1, -1), "Helvetica", SIZE),
            ("FONT", (0, 0), (-1, 0), "Helvetica-Bold", SIZE),
            ("GRID", (0, 0), (-1, -1), 0.25, RULE),
            ("ALIGN", (1, 0), (-1, -1), "RIGHT"),
            ("LEFTPADDING", (0, 0), (-1, -1), 2),
            ("RIGHTPADDING", (0, 0), (-1, -1), 2),
            ("TOPPADDING", (0, 0), (-1, -1), 1),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 2),
        ],
        repeat_header=True,
    )

    totals = present(
        [
            ("Subtotal", maybe(invoice.subtotal, loc.amount)),
            (f"{tax_label} {loc.rate(doc.tax_rate)}%", maybe(invoice.tax, loc.amount)),
            ("Total due", maybe(invoice.total, lambda v: f"{code} {loc.amount(v)}")),
        ]
    )
    totals_line = "&nbsp;&nbsp;&nbsp;&nbsp;".join(
        f"{label} <b>{value}</b>" for label, value in totals
    )

    story: list[Flowable] = [
        para("TAX INVOICE", 11, bold=True),
        para(name_line, SIZE),
        para(", ".join(address_lines(supplier.address)), SIZE, color=MUTED),
        Spacer(1, 3 * mm),
        para(meta_line, SIZE),
        para(
            f"<b>Sold to</b> {BUYER.name}, {', '.join(address_lines(BUYER.address))}",
            SIZE,
        ),
        Spacer(1, 3 * mm),
        lines,
        Spacer(1, 2 * mm),
        para(totals_line, SIZE + 0.5, align=2),
    ]

    def footer(page: int) -> str:
        return f"Page {page}"

    return build_pdf(story, title=doc.doc_id, footer=footer, top_margin=12 * mm)
