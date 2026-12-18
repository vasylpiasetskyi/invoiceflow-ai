"""Small PDFs built in memory for upload and worker tests."""

import io

from pypdf import PdfWriter
from reportlab.lib.pagesizes import A4
from reportlab.pdfgen import canvas


def make_pdf(pages: int = 1, *, title: str = "test", encrypted: bool = False) -> bytes:
    """A PDF with blank pages. A different `title` gives different bytes (another hash)."""
    writer = PdfWriter()
    for _ in range(pages):
        writer.add_blank_page(width=595, height=842)
    writer.add_metadata({"/Title": title})
    if encrypted:
        writer.encrypt(user_password="test")  # noqa: S106  # a throwaway test file
    buffer = io.BytesIO()
    writer.write(buffer)
    return buffer.getvalue()


def make_text_pdf(lines: list[str]) -> bytes:
    """A one-page PDF with a text layer, one string per printed line."""
    buffer = io.BytesIO()
    page = canvas.Canvas(buffer, pagesize=A4)
    y = 800.0
    for line in lines:
        page.drawString(50, y, line)
        y -= 16
    page.save()
    return buffer.getvalue()
