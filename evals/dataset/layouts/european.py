"""European layout: centred letterhead, comma decimals, dd.mm.yyyy dates, net/VAT/gross wording."""

from reportlab.lib.units import mm
from reportlab.platypus import Flowable, Spacer

from evals.dataset.layouts.common import (
    CONTENT_WIDTH,
    EUROPEAN,
    INK,
    MUTED,
    RULE,
    address_lines,
    build_pdf,
    currency,
    maybe,
    para,
    plain_table,
    present,
    text,
)
from evals.dataset.models import BUYER, DocumentTruth, Supplier

LOCALE = EUROPEAN
# Line descriptions are not wrapped: tests check the longest one fits in this space.
DESCRIPTION_WIDTH = CONTENT_WIDTH - 82 * mm
DESCRIPTION_ROOM = DESCRIPTION_WIDTH - 2 * 3
TABLE_FONT_SIZE = 9


def render(doc: DocumentTruth, supplier: Supplier) -> bytes:
    invoice = doc.invoice
    loc = LOCALE
    _, symbol = currency(doc)

    letterhead = [
        para(text(invoice.supplier_name or ""), 14, bold=True, align=1),
        para(" | ".join(address_lines(supplier.address)), 8.5, color=MUTED, align=1),
    ]
    if invoice.supplier_tax_id:
        letterhead.append(para(f"VAT ID: {text(invoice.supplier_tax_id)}", 8.5, align=1))

    sender_line = para(
        f"{text(invoice.supplier_name or '')}, {supplier.address.street}, "
        f"{supplier.address.postcode} {supplier.address.city}",
        6.5,
        color=MUTED,
    )
    recipient = [
        sender_line,
        Spacer(1, 2 * mm),
        para(BUYER.name, 10),
        *(para(line, 10) for line in address_lines(BUYER.address)),
    ]
    info = present(
        [
            ("Invoice no.", invoice.invoice_number),
            ("Invoice date", maybe(invoice.invoice_date, loc.date)),
            ("Payable by", maybe(invoice.due_date, loc.date)),
            ("Your order no.", invoice.po_number),
            ("Customer VAT ID", BUYER.tax_id),
        ]
    )
    info_table = plain_table(
        info, [32 * mm, 38 * mm], [("FONT", (0, 0), (0, -1), "Helvetica", 8.5)]
    )
    window = plain_table([[recipient, info_table]], [CONTENT_WIDTH - 70 * mm, 70 * mm])

    rows: list[list[object]] = [
        ["Pos.", "Description", "Qty", f"Unit price {symbol}", f"Net {symbol}"]
    ]
    for position, line in enumerate(invoice.line_items, start=1):
        rows.append(
            [
                str(position),
                line.description,
                maybe(line.quantity, loc.quantity) or "",
                maybe(line.unit_price, loc.amount) or "",
                maybe(line.amount, loc.amount) or "",
            ]
        )
    lines = plain_table(
        rows,
        [12 * mm, DESCRIPTION_WIDTH, 16 * mm, 27 * mm, 27 * mm],
        [
            ("FONT", (0, 0), (-1, 0), "Helvetica-Bold", 8.5),
            ("LINEABOVE", (0, 0), (-1, 0), 0.8, INK),
            ("LINEBELOW", (0, 0), (-1, 0), 0.8, INK),
            ("LINEBELOW", (0, -1), (-1, -1), 0.8, INK),
            ("GRID", (0, 1), (-1, -1), 0.25, RULE),
            ("ALIGN", (2, 0), (-1, -1), "RIGHT"),
            ("LEFTPADDING", (0, 0), (-1, -1), 3),
            ("RIGHTPADDING", (0, 0), (-1, -1), 3),
            ("TOPPADDING", (0, 0), (-1, -1), 3),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
        ],
        repeat_header=True,
    )

    totals_rows = present(
        [
            ("Net total", maybe(invoice.subtotal, lambda v: f"{loc.amount(v)} {symbol}")),
            (
                f"VAT {loc.rate(doc.tax_rate)} %",
                maybe(invoice.tax, lambda v: f"{loc.amount(v)} {symbol}"),
            ),
            ("Gross total", maybe(invoice.total, lambda v: f"{loc.amount(v)} {symbol}")),
        ]
    )
    totals = plain_table(
        [["", label, value] for label, value in totals_rows],
        [CONTENT_WIDTH - 70 * mm, 35 * mm, 35 * mm],
        [
            ("ALIGN", (2, 0), (2, -1), "RIGHT"),
            ("FONT", (1, -1), (-1, -1), "Helvetica-Bold", 10),
            ("LINEBELOW", (1, -1), (-1, -1), 1.2, INK),
            ("TOPPADDING", (0, 0), (-1, -1), 2),
        ],
    )

    story: list[Flowable] = [
        *letterhead,
        Spacer(1, 10 * mm),
        window,
        Spacer(1, 10 * mm),
        para("INVOICE", 16, bold=True),
        Spacer(1, 4 * mm),
        lines,
        Spacer(1, 4 * mm),
        totals,
        Spacer(1, 8 * mm),
        para("Delivery date equals invoice date unless stated otherwise.", 8, color=MUTED),
    ]

    def footer(page: int) -> str:
        return f"Page {page}"

    return build_pdf(story, title=doc.doc_id, footer=footer)
