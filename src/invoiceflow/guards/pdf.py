"""Upload guards for PDFs: size, type (magic bytes), readable, page count.

A scan without a text layer passes: whether a PDF has text is the worker's concern,
because OCR may handle it later. These checks only keep out what can never be processed.
"""

import io

from pypdf import PdfReader

from invoiceflow.extraction.pdf_text import PDF_MAGIC


class UploadRejectedError(ValueError):
    """The upload breaks a guard. The message is safe to show to the caller."""


class EmptyFileError(UploadRejectedError):
    pass


class FileTooLargeError(UploadRejectedError):
    pass


class NotAPdfError(UploadRejectedError):
    pass


class UnreadablePdfError(UploadRejectedError):
    pass


class TooManyPagesError(UploadRejectedError):
    pass


def check_size(size: int, *, max_bytes: int) -> None:
    if size == 0:
        raise EmptyFileError("the file is empty")
    if size > max_bytes:
        raise FileTooLargeError(f"the file is larger than {max_bytes} bytes")


def check_pdf(data: bytes, *, max_bytes: int, max_pages: int) -> int:
    """Check an uploaded file and return its page count."""
    check_size(len(data), max_bytes=max_bytes)
    if not data.startswith(PDF_MAGIC):
        raise NotAPdfError("the file is not a PDF")
    try:
        reader = PdfReader(io.BytesIO(data))
        encrypted = reader.is_encrypted
        pages = 0 if encrypted else len(reader.pages)
    # pypdf raises many exception types on malformed files; all mean "cannot read it".
    except Exception as exc:
        raise UnreadablePdfError("the PDF cannot be read") from exc
    if encrypted:
        raise UnreadablePdfError("the PDF is encrypted")
    if pages == 0:
        raise UnreadablePdfError("the PDF has no pages")
    if pages > max_pages:
        raise TooManyPagesError(f"the PDF has {pages} pages; the limit is {max_pages}")
    return pages
