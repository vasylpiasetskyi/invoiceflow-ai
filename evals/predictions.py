"""One prediction per document, as a model run (or a hand-made test file) reports it."""

from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from evals.dataset.models import ProblemKind
from invoiceflow.extraction.schema import Invoice

Route = Literal["auto_approved", "needs_review", "failed"]


class Prediction(BaseModel):
    """What the system produced for one document.

    Optional parts are `None` when the system does not produce them yet (no checks
    before the business-rule milestone, no routing before review). Metrics that need
    them are then reported as not available.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    doc_id: str
    model: str
    prompt_version: str
    invoice: Invoice | None = Field(description="None when extraction failed.")
    problems: list[ProblemKind] | None = None
    route: Route | None = None
    cost_usd: Decimal | None = Field(default=None, ge=0)
    latency_ms: float | None = Field(default=None, ge=0)
    # Run details for error analysis; the scores do not use them.
    attempts: int | None = Field(default=None, ge=0)
    input_tokens: int | None = Field(default=None, ge=0)
    output_tokens: int | None = Field(default=None, ge=0)
    error: str | None = Field(default=None, description="Why extraction failed.")
    validation_problems: list[str] = Field(
        default_factory=list, description="What was wrong with the last invalid answer."
    )
