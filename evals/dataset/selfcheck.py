"""Check that a rendered PDF really shows every ground-truth value.

The text is read back with pypdf, the same kind of text layer an extractor sees.
Whitespace is ignored on both sides, so line breaks and cell padding do not matter.
A line item must appear as one run (description, quantity, unit price, amount in
order), so a value cannot be "found" in some other row.
"""

import io
import re

from pypdf import PdfReader

from evals.dataset.layouts import LOCALES
from evals.dataset.layouts.common import CURRENCY_SYMBOLS
from evals.dataset.models import DocumentTruth

_WHITESPACE = re.compile(r"\s+")

# Each entry lists the accepted printed forms of one truth value; one of them must appear.
Snippet = tuple[str, ...]


def pdf_text(pdf: bytes) -> str:
    reader = PdfReader(io.BytesIO(pdf))
    return "\n".join(page.extract_text() for page in reader.pages)


def page_count(pdf: bytes) -> int:
    return len(PdfReader(io.BytesIO(pdf)).pages)


def expected_snippets(doc: DocumentTruth) -> list[Snippet]:
    """The printed form of every truth value, formatted as the layout prints it."""
    loc = LOCALES[doc.layout]
    invoice = doc.invoice
    snippets: list[Snippet] = [
        (value,)
        for value in (
            invoice.supplier_name,
            invoice.supplier_tax_id,
            invoice.invoice_number,
            invoice.po_number,
        )
        if value
    ]
    if invoice.currency:
        # A layout may print only the symbol; reading EUR from "€" is the extractor's job.
        symbol = CURRENCY_SYMBOLS.get(invoice.currency, invoice.currency)
        snippets.append((invoice.currency, symbol))
    snippets += [(loc.date(value),) for value in (invoice.invoice_date, invoice.due_date) if value]
    snippets += [
        (loc.amount(value),)
        for value in (invoice.subtotal, invoice.tax, invoice.total)
        if value is not None
    ]
    for line in invoice.line_items:
        parts = [line.description]
        if line.quantity is not None:
            parts.append(loc.quantity(line.quantity))
        if line.unit_price is not None:
            parts.append(loc.amount(line.unit_price))
        if line.amount is not None:
            parts.append(loc.amount(line.amount))
        snippets.append(("".join(parts),))
    return snippets


def missing_snippets(pdf: bytes, doc: DocumentTruth) -> list[Snippet]:
    """Truth values that cannot be found in the PDF's text. Empty means the check passed."""
    page_text = _WHITESPACE.sub("", pdf_text(pdf))
    return [
        snippet
        for snippet in expected_snippets(doc)
        if not any(_WHITESPACE.sub("", form) in page_text for form in snippet)
    ]
