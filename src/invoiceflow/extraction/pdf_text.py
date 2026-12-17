"""Text of a PDF, laid out for an LLM to read.

pypdf's layout mode keeps each printed line together, so a label stays on the same
line as its value and a table row stays one line. Layout mode pads columns with long
runs of spaces; those are shortened to a fixed gap to save tokens. Text PDFs only:
a scan without a text layer is rejected, not returned as an empty string.
"""

import io
import re
from dataclasses import dataclass

from pypdf import PdfReader
from pypdf.errors import PdfReadError

PDF_MAGIC = b"%PDF-"
COLUMN_GAP = "   "

_LONG_SPACES = re.compile(r" {3,}")
_BLANK_LINES = re.compile(r"\n{3,}")


class PdfTextError(ValueError):
    """The file cannot give text for extraction."""


class NotAPdfError(PdfTextError):
    pass


class UnreadablePdfError(PdfTextError):
    pass


class NoTextLayerError(PdfTextError):
    pass


@dataclass(frozen=True)
class PdfText:
    pages: list[str]

    @property
    def text(self) -> str:
        """All pages, each under a `--- page N ---` marker."""
        return "\n\n".join(
            f"--- page {number} ---\n{page}" for number, page in enumerate(self.pages, start=1)
        )


def clean_page(raw: str) -> str:
    lines = [_LONG_SPACES.sub(COLUMN_GAP, line.rstrip()) for line in raw.splitlines()]
    return _BLANK_LINES.sub("\n\n", "\n".join(lines)).strip("\n")


def extract_pdf_text(data: bytes) -> PdfText:
    """Read the text of every page. Raises `PdfTextError` when there is none to read."""
    if not data.startswith(PDF_MAGIC):
        raise NotAPdfError("file is not a PDF")
    try:
        reader = PdfReader(io.BytesIO(data))
        if reader.is_encrypted:
            raise UnreadablePdfError("PDF is encrypted")
        pages = [clean_page(page.extract_text(extraction_mode="layout")) for page in reader.pages]
    except PdfReadError as error:
        raise UnreadablePdfError(f"PDF cannot be read: {error}") from error
    if not pages:
        raise UnreadablePdfError("PDF has no pages")
    if not any(page.strip() for page in pages):
        raise NoTextLayerError("PDF has no text layer (a scan needs OCR)")
    return PdfText(pages=pages)
