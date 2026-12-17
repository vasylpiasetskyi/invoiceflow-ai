"""Small PDFs built in memory for upload tests."""

import io

from pypdf import PdfWriter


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
