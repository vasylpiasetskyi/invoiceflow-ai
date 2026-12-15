"""Classic layout: letterhead, details on the right, one table, tax ID in the footer."""

from reportlab.lib.units import mm
from reportlab.platypus import Flowable, Spacer

from evals.dataset.layouts.common import (
    CONTENT_WIDTH,
    ENGLISH_LONG,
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

LOCALE = ENGLISH_LONG
# Line descriptions are not wrapped: tests check the longest one fits in this space.
DESCRIPTION_WIDTH = CONTENT_WIDTH - 75 * mm
DESCRIPTION_ROOM = DESCRIPTION_WIDTH  # no cell padding
TABLE_FONT_SIZE = 9


def render(doc: DocumentTruth, supplier: Supplier) -> bytes:
    invoice = doc.invoice
    loc = LOCALE
    code, symbol = currency(doc)
    tax_label, tax_id_label = tax_labels(doc)

    letterhead = plain_table(
        [
            [
                [
                    para(text(invoice.supplier_name or ""), 15, bold=True),
                    *(para(line, 9, color=MUTED) for line in address_lines(supplier.address)),
                ],
                para("INVOICE", 22, bold=True, align=2),
            ]
        ],
        [CONTENT_WIDTH * 0.62, CONTENT_WIDTH * 0.38],
    )

    details = present(
        [
            ("Invoice number", invoice.invoice_number),
            ("Invoice date", maybe(invoice.invoice_date, loc.date)),
            ("Due date", maybe(invoice.due_date, loc.date)),
            ("Your PO number", invoice.po_number),
            ("Currency", code),
        ]
    )
    bill_to = [
        para("Bill to", 8, bold=True, color=MUTED),
        para(BUYER.name, 9, bold=True),
        *(para(line) for line in address_lines(BUYER.address)),
        para(f"VAT No. {BUYER.tax_id}", 8, color=MUTED),
    ]
    details_table = plain_table(details, [32 * mm, 45 * mm], [("ALIGN", (1, 0), (1, -1), "RIGHT")])
    parties = plain_table(
        [[bill_to, details_table]],
        [CONTENT_WIDTH - 77 * mm, 77 * mm],
    )

    rows: list[list[object]] = [["Description", "Qty", "Unit price", "Amount"]]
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
        [DESCRIPTION_WIDTH, 15 * mm, 30 * mm, 30 * mm],
        [
            ("FONT", (0, 0), (-1, 0), "Helvetica-Bold", 9),
            ("LINEBELOW", (0, 0), (-1, 0), 0.8, MUTED),
            ("LINEBELOW", (0, 1), (-1, -1), 0.3, RULE),
            ("ALIGN", (1, 0), (-1, -1), "RIGHT"),
            ("TOPPADDING", (0, 0), (-1, -1), 4),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
        ],
        repeat_header=True,
    )

    totals_rows = present(
        [
            ("Subtotal", maybe(invoice.subtotal, loc.amount)),
            (f"{tax_label} {loc.rate(doc.tax_rate)}%", maybe(invoice.tax, loc.amount)),
            ("Total due", maybe(invoice.total, lambda v: f"{symbol}{loc.amount(v)}")),
        ]
    )
    totals = plain_table(
        [["", label, value] for label, value in totals_rows],
        [CONTENT_WIDTH - 75 * mm, 45 * mm, 30 * mm],
        [
            ("ALIGN", (1, 0), (-1, -1), "RIGHT"),
            ("FONT", (1, -1), (-1, -1), "Helvetica-Bold", 10),
            ("LINEABOVE", (1, -1), (-1, -1), 0.8, MUTED),
            ("TOPPADDING", (0, 0), (-1, -1), 3),
        ],
    )

    story: list[Flowable] = [
        letterhead,
        Spacer(1, 10 * mm),
        parties,
        Spacer(1, 10 * mm),
        lines,
        Spacer(1, 4 * mm),
        totals,
        Spacer(1, 10 * mm),
        para("Thank you for your business. Please quote the invoice number with your payment."),
    ]

    footer_parts = [invoice.supplier_name or ""]
    if invoice.supplier_tax_id:
        footer_parts.append(f"{tax_id_label} {invoice.supplier_tax_id}")

    def footer(page: int) -> str:
        return " | ".join([*footer_parts, f"Page {page}"])

    return build_pdf(story, title=doc.doc_id, footer=footer)
