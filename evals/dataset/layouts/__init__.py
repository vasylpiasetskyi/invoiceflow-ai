"""PDF layouts for the synthetic dataset. Each one differs in structure, not only in colour."""

from collections.abc import Callable

from evals.dataset.layouts import classic, compact, european, modern
from evals.dataset.layouts.common import Locale
from evals.dataset.models import DocumentTruth, Layout, Supplier

Renderer = Callable[[DocumentTruth, Supplier], bytes]

RENDERERS: dict[Layout, Renderer] = {
    "classic": classic.render,
    "modern": modern.render,
    "european": european.render,
    "compact": compact.render,
}
LOCALES: dict[Layout, Locale] = {
    "classic": classic.LOCALE,
    "modern": modern.LOCALE,
    "european": european.LOCALE,
    "compact": compact.LOCALE,
}


def render_pdf(doc: DocumentTruth, supplier: Supplier) -> bytes:
    """Render one document as PDF bytes. Same input, same bytes."""
    return RENDERERS[doc.layout](doc, supplier)
