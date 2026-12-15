"""Modern layout: two-column header, horizontal meta strip, numbered rows, summary box."""

from reportlab.lib import colors
from reportlab.lib.units import mm
from reportlab.platypus import Flowable, Spacer

from evals.dataset.layouts.common import (
    CONTENT_WIDTH,
    ENGLISH_ISO,
    MUTED,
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

LOCALE = ENGLISH_ISO
ACCENT = colors.HexColor("#0b6e4f")
# Line descriptions are not wrapped: tests check the longest one fits in this space.
DESCRIPTION_WIDTH = CONTENT_WIDTH - 86 * mm
DESCRIPTION_ROOM = DESCRIPTION_WIDTH - 2 * 5
TABLE_FONT_SIZE = 9
BAND = colors.HexColor("#eef5f1")


def render(doc: DocumentTruth, supplier: Supplier) -> bytes:
    invoice = doc.invoice
    loc = LOCALE
    code, _ = currency(doc)
    tax_label, tax_id_label = tax_labels(doc)

    title = [para("Invoice", 26, bold=True, color=ACCENT)]
    if invoice.invoice_number:
        title.append(para(f"No. {text(invoice.invoice_number)}", 11, bold=True))
    supplier_block = [
        para(text(invoice.supplier_name or ""), 11, bold=True, align=2),
        *(para(line, 8.5, color=MUTED, align=2) for line in address_lines(supplier.address)),
    ]
    if invoice.supplier_tax_id:
        supplier_block.append(
            para(f"{tax_id_label}: {text(invoice.supplier_tax_id)}", 8.5, align=2)
        )
    header = plain_table([[title, supplier_block]], [CONTENT_WIDTH / 2, CONTENT_WIDTH / 2])

    meta = present(
        [
            ("Issue date", maybe(invoice.invoice_date, loc.date)),
            ("Due date", maybe(invoice.due_date, loc.date)),
            ("Purchase order", invoice.po_number),
            ("Currency", code),
        ]
    )
    strip = plain_table(
        [[label.upper() for label, _ in meta], [value for _, value in meta]],
        [CONTENT_WIDTH / len(meta)] * len(meta),
        [
            ("BACKGROUND", (0, 0), (-1, -1), BAND),
            ("FONT", (0, 0), (-1, 0), "Helvetica", 7),
            ("TEXTCOLOR", (0, 0), (-1, 0), MUTED),
            ("FONT", (0, 1), (-1, 1), "Helvetica-Bold", 10),
            ("LEFTPADDING", (0, 0), (-1, -1), 8),
            ("TOPPADDING", (0, 0), (-1, -1), 5),
            ("BOTTOMPADDING", (0, 1), (-1, 1), 7),
        ],
    )

    billed = [
        para("BILLED TO", 7, color=MUTED),
        para(f"{BUYER.name}, {', '.join(address_lines(BUYER.address))}", 9),
    ]

    rows: list[list[object]] = [["#", "Item", "Quantity", "Price", "Total"]]
    for number, line in enumerate(invoice.line_items, start=1):
        rows.append(
            [
                str(number),
                line.description,
                maybe(line.quantity, loc.quantity) or "",
                maybe(line.unit_price, loc.amount) or "",
                maybe(line.amount, loc.amount) or "",
            ]
        )
    lines = plain_table(
        rows,
        [8 * mm, DESCRIPTION_WIDTH, 22 * mm, 28 * mm, 28 * mm],
        [
            ("BACKGROUND", (0, 0), (-1, 0), ACCENT),
            ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
            ("FONT", (0, 0), (-1, 0), "Helvetica-Bold", 8.5),
            ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, BAND]),
            ("ALIGN", (2, 0), (-1, -1), "RIGHT"),
            ("LEFTPADDING", (0, 0), (-1, -1), 5),
            ("RIGHTPADDING", (0, 0), (-1, -1), 5),
            ("TOPPADDING", (0, 0), (-1, -1), 5),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
        ],
        repeat_header=True,
    )

    summary_rows = present(
        [
            ("Net", maybe(invoice.subtotal, loc.amount)),
            (f"{tax_label} ({loc.rate(doc.tax_rate)}%)", maybe(invoice.tax, loc.amount)),
            ("Amount due", maybe(invoice.total, lambda v: f"{code} {loc.amount(v)}")),
        ]
    )
    summary = plain_table(
        [["", label, value] for label, value in summary_rows],
        [CONTENT_WIDTH - 80 * mm, 40 * mm, 40 * mm],
        [
            ("BACKGROUND", (1, 0), (-1, -1), BAND),
            ("ALIGN", (2, 0), (2, -1), "RIGHT"),
            ("FONT", (1, -1), (-1, -1), "Helvetica-Bold", 11),
            ("TEXTCOLOR", (1, -1), (-1, -1), ACCENT),
            ("LEFTPADDING", (1, 0), (-1, -1), 8),
            ("RIGHTPADDING", (1, 0), (-1, -1), 8),
            ("TOPPADDING", (0, 0), (-1, -1), 5),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
        ],
    )

    story: list[Flowable] = [
        header,
        Spacer(1, 8 * mm),
        strip,
        Spacer(1, 6 * mm),
        *billed,
        Spacer(1, 6 * mm),
        lines,
        Spacer(1, 5 * mm),
        summary,
    ]

    def footer(page: int) -> str:
        return f"Questions about this invoice? Reply to the sender. Page {page}"

    return build_pdf(story, title=doc.doc_id, footer=footer)
