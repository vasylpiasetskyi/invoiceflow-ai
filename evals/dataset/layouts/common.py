"""Formatting and PDF building shared by all layouts."""

import html
import io
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any, Literal

from reportlab.lib import colors
from reportlab.lib.colors import Color
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.pdfgen.canvas import Canvas
from reportlab.platypus import Flowable, Paragraph, SimpleDocTemplate, Table, TableStyle

from evals.dataset.models import Address, DocumentTruth

_MONTHS = (
    "January",
    "February",
    "March",
    "April",
    "May",
    "June",
    "July",
    "August",
    "September",
    "October",
    "November",
    "December",
)
CURRENCY_SYMBOLS = {"EUR": "€", "GBP": "£", "USD": "$"}

INK = colors.HexColor("#1f2933")
MUTED = colors.HexColor("#616e7c")
RULE = colors.HexColor("#cbd2d9")
PAGE_WIDTH, PAGE_HEIGHT = A4
MARGIN = 18 * mm
CONTENT_WIDTH = PAGE_WIDTH - 2 * MARGIN


@dataclass(frozen=True)
class Locale:
    """How a layout prints numbers and dates."""

    decimal: str
    thousands: str
    date_style: str  # "long" 14 March 2026, "iso", "dotted" 14.03.2026, "us" Mar 14, 2026

    def amount(self, value: Decimal) -> str:
        text = f"{value:,.2f}"
        return text.translate({ord(","): self.thousands, ord("."): self.decimal})

    def quantity(self, value: Decimal) -> str:
        return f"{value:f}".replace(".", self.decimal)

    def date(self, value: date) -> str:
        month = _MONTHS[value.month - 1]
        if self.date_style == "iso":
            return value.isoformat()
        if self.date_style == "dotted":
            return f"{value.day:02d}.{value.month:02d}.{value.year}"
        if self.date_style == "us":
            return f"{month[:3]} {value.day}, {value.year}"
        return f"{value.day} {month} {value.year}"

    def rate(self, value: Decimal) -> str:
        return f"{value.normalize():f}".replace(".", self.decimal)


ENGLISH_LONG = Locale(decimal=".", thousands=",", date_style="long")
ENGLISH_ISO = Locale(decimal=".", thousands=",", date_style="iso")
ENGLISH_US = Locale(decimal=".", thousands=",", date_style="us")
EUROPEAN = Locale(decimal=",", thousands=".", date_style="dotted")


Align = Literal[0, 1, 2]  # left, centre, right
# A ReportLab table style command, such as ("ALIGN", (1, 0), (-1, -1), "RIGHT").
Command = tuple[Any, ...]


def para(
    markup: str, size: float = 9, *, bold: bool = False, color: Color = INK, align: Align = 0
) -> Paragraph:
    """A paragraph of text. `markup` is ReportLab markup: escape values with `text()`."""
    paragraph_style = ParagraphStyle(
        name=f"p{size}{bold}{align}",
        fontName="Helvetica-Bold" if bold else "Helvetica",
        fontSize=size,
        leading=size * 1.3,
        textColor=color,
        alignment=align,
    )
    return Paragraph(markup, paragraph_style)


def address_lines(address: Address) -> list[str]:
    return [address.street, f"{address.postcode} {address.city}", address.country]


def currency(doc: DocumentTruth) -> tuple[str, str]:
    """Currency code and symbol to print. Currency is never a missing field."""
    code = doc.invoice.currency or ""
    return code, CURRENCY_SYMBOLS.get(code, code)


def tax_labels(doc: DocumentTruth) -> tuple[str, str]:
    """Wording for the tax line and the tax ID: sales tax and EIN in the US, VAT elsewhere."""
    if doc.invoice.currency == "USD":
        return "Sales tax", "EIN"
    return "VAT", "VAT No."


def present(pairs: Sequence[tuple[str, str | None]]) -> list[tuple[str, str]]:
    """Keep only label/value pairs whose value is on the document."""
    return [(label, value) for label, value in pairs if value]


def maybe[T](value: T | None, formatter: Callable[[T], str]) -> str | None:
    """Format a value that may be missing from the document."""
    return None if value is None else formatter(value)


def text(value: str) -> str:
    """Escape a value for a Paragraph, whose text is markup."""
    return html.escape(value, quote=False)


def plain_table(
    rows: Sequence[Sequence[object]],
    widths: Sequence[float],
    commands: Sequence[Command] = (),
    *,
    repeat_header: bool = False,
) -> Table:
    table = Table(
        [list(row) for row in rows], colWidths=list(widths), repeatRows=1 if repeat_header else 0
    )
    base: list[Command] = [
        ("FONT", (0, 0), (-1, -1), "Helvetica", 9),
        ("TEXTCOLOR", (0, 0), (-1, -1), INK),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (-1, -1), 0),
        ("RIGHTPADDING", (0, 0), (-1, -1), 0),
    ]
    table.setStyle(TableStyle([*base, *commands]))
    return table


PageCallback = Callable[[Canvas, SimpleDocTemplate], None]


def build_pdf(
    story: list[Flowable],
    *,
    title: str,
    footer: Callable[[int], str],
    top_margin: float = MARGIN,
) -> bytes:
    """Render a story to PDF bytes. `invariant` makes the bytes repeatable."""
    buffer = io.BytesIO()
    template = SimpleDocTemplate(
        buffer,
        pagesize=A4,
        leftMargin=MARGIN,
        rightMargin=MARGIN,
        topMargin=top_margin,
        bottomMargin=MARGIN + 6 * mm,
        title=title,
        author="InvoiceFlow AI synthetic dataset",
        invariant=1,
    )

    def draw_footer(canvas: Canvas, template: SimpleDocTemplate) -> None:
        canvas.saveState()
        canvas.setFont("Helvetica", 7.5)
        canvas.setFillColor(MUTED)
        canvas.drawString(MARGIN, MARGIN, footer(canvas.getPageNumber()))
        canvas.restoreState()

    template.build(story, onFirstPage=draw_footer, onLaterPages=draw_footer)
    return buffer.getvalue()
