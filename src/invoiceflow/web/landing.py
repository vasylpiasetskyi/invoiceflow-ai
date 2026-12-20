"""What the landing page shows. Every figure is copied from one committed eval report;
a unit test reads that report and fails if a figure here differs from it."""

from dataclasses import dataclass

REPORT = "evals/reports/2026-12-20-v1-qwen3.5-4b-vs-qwen3.5-9b.json"
REPORT_PAGE = "evals/reports/2026-12-20-v1-qwen3.5-4b-vs-qwen3.5-9b.md"
SOURCE_URL = "https://github.com/vasylpiasetskyi/invoiceflow-ai"
REPORT_URL = f"{SOURCE_URL}/blob/main/{REPORT_PAGE}"
MODEL = "qwen3.5:9b"


@dataclass(frozen=True)
class Figure:
    label: str
    successes: int
    total: int
    # The report's metric this figure comes from: runs[MODEL].metrics.<path>.
    metric: str

    @property
    def percent(self) -> str:
        return f"{100 * self.successes / self.total:.1f}%"


FIGURES = (
    Figure("Invoices with every field read right", 136, 150, "document_all_correct"),
    Figure("Approved without a person", 102, 150, "routing.auto_approved"),
    Figure("Misread invoices sent to a reviewer", 14, 14, "routing.wrong_caught"),
    Figure("Approved invoices with a misread field", 0, 102, "routing.auto_approved_wrong"),
)

# With few misreads, the share caught is uncertain: the Wilson 95% lower bound from the report.
CAUGHT_LOWER_BOUND = "78.5%"
