"""Routing: whether a processed document can be approved without a person.

A pure function of what processing produced: the check results (or why there are none)
and whether the supplier has been seen before. It does no I/O; the worker and the evals
call it with what they know.
"""

from enum import StrEnum

from pydantic import BaseModel, ConfigDict

from invoiceflow.checks import CheckName, CheckReport, Outcome

# Stored with every routing result, like the checks version. A change in what sends a
# document to review is a new version.
ROUTING_VERSION = "routing-v1"


class Route(StrEnum):
    AUTO_APPROVED = "auto_approved"
    NEEDS_REVIEW = "needs_review"


class ReasonCode(StrEnum):
    # The model's answer failed validation, also after the retry: no invoice to check.
    EXTRACTION_INVALID = "extraction_invalid"
    # A business check failed; `check` names it.
    CHECK_FAILED = "check_failed"
    # No earlier approved invoice of this supplier in the tenant.
    NEW_SUPPLIER = "new_supplier"
    # Processed before routing existed; set by the migration that added routing.
    NOT_ROUTED = "not_routed"


class RoutingReason(BaseModel):
    """Why a document needs a person: a code to count by, a sentence to read."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    code: ReasonCode
    message: str
    check: CheckName | None = None  # set for `check_failed`


class Routing(BaseModel):
    """The decision for one document, as stored and as the API returns it."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    version: str
    route: Route
    reasons: list[RoutingReason] = []


def route_document(
    checks: CheckReport | None,
    *,
    supplier_seen: bool,
    extraction_error: str | None = None,
) -> Routing:
    """Auto-approve only when every rule is satisfied; otherwise list every reason.

    `checks` is None when the model's answer was invalid: then there is no invoice, so
    neither the checks nor the supplier can be judged, and the one reason says why.
    A missing required field arrives as a failed `required_fields` check.
    """
    if checks is None:
        detail = f": {extraction_error}" if extraction_error else ""
        reason = RoutingReason(
            code=ReasonCode.EXTRACTION_INVALID,
            message=f"the model's answer was not a valid invoice{detail}",
        )
        return _decided([reason])

    reasons = [
        RoutingReason(
            code=ReasonCode.CHECK_FAILED,
            message=f"{result.name} failed: {'; '.join(result.reasons)}",
            check=result.name,
        )
        for result in checks.results
        if result.outcome is Outcome.FAILED
    ]
    if not supplier_seen:
        reasons.append(
            RoutingReason(
                code=ReasonCode.NEW_SUPPLIER,
                message="first invoice from this supplier: no earlier approved invoice",
            )
        )
    return _decided(reasons)


def _decided(reasons: list[RoutingReason]) -> Routing:
    return Routing(
        version=ROUTING_VERSION,
        route=Route.NEEDS_REVIEW if reasons else Route.AUTO_APPROVED,
        reasons=reasons,
    )
