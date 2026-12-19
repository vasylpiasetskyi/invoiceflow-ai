import pytest

from invoiceflow.documents.upload import DEFAULT_FILENAME, display_filename
from invoiceflow.guards.pdf import (
    EmptyFileError,
    FileTooLargeError,
    NotAPdfError,
    TooManyPagesError,
    UnreadablePdfError,
    UploadRejectedError,
    check_pdf,
)
from tests.pdfs import make_pdf

LIMITS = {"max_bytes": 100_000, "max_pages": 3}


@pytest.mark.parametrize("pages", [1, 3])
def test_a_pdf_within_the_limits_passes_with_its_page_count(pages: int) -> None:
    assert check_pdf(make_pdf(pages), **LIMITS) == pages


@pytest.mark.parametrize(
    ("data", "error"),
    [
        (b"", EmptyFileError),
        (b"%PDF-" + b"0" * 100_000, FileTooLargeError),
        (b"PK\x03\x04 a zip file", NotAPdfError),
        (b"<html>%PDF-</html>", NotAPdfError),  # the magic must come first
        (b"%PDF-1.7\nnot really a pdf", UnreadablePdfError),
        (make_pdf(0), UnreadablePdfError),
        (make_pdf(1, encrypted=True), UnreadablePdfError),
        (make_pdf(4), TooManyPagesError),
    ],
    ids=[
        "empty",
        "too-large",
        "zip",
        "magic-not-first",
        "garbage",
        "no-pages",
        "encrypted",
        "4-pages",
    ],
)
def test_files_that_break_a_guard_are_rejected(
    data: bytes, error: type[UploadRejectedError]
) -> None:
    with pytest.raises(error):
        check_pdf(data, **LIMITS)


def test_size_is_checked_before_parsing() -> None:
    # Over the limit and not a PDF: the cheap size check answers first.
    with pytest.raises(FileTooLargeError):
        check_pdf(b"x" * 100_001, **LIMITS)


@pytest.mark.parametrize(
    ("raw", "shown"),
    [
        ("invoice.pdf", "invoice.pdf"),
        ("../../etc/passwd", "passwd"),
        ("C:\\Users\\me\\invoice 7.pdf", "invoice 7.pdf"),
        ("bad\x00name\r\n.pdf", "badname.pdf"),
        ("", DEFAULT_FILENAME),
        (None, DEFAULT_FILENAME),
        ("../", DEFAULT_FILENAME),
        ("a" * 300 + ".pdf", "a" * 255),
    ],
)
def test_display_filename_keeps_only_a_safe_base_name(raw: str | None, shown: str) -> None:
    assert display_filename(raw) == shown
