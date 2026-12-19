"""Routing rules: each alone, in combination, and the invalid-answer case."""

import pytest

from invoiceflow.checks import CHECKS_VERSION, CheckName, CheckReport, CheckResult, Outcome
from invoiceflow.review import (
    ROUTING_VERSION,
    ReasonCode,
    Route,
    Routing,
    RoutingReason,
    route_document,
)


def report(*results: CheckResult) -> CheckReport:
    """Every check passed, except the ones given."""
    given = {result.name: result for result in results}
    return CheckReport(
        version=CHECKS_VERSION,
        results=[
            given.get(name, CheckResult(name=name, outcome=Outcome.PASSED)) for name in CheckName
        ],
    )


def failed(name: CheckName, *reasons: str) -> CheckResult:
    return CheckResult(name=name, outcome=Outcome.FAILED, reasons=list(reasons))


def codes(routing: Routing) -> list[ReasonCode]:
    return [reason.code for reason in routing.reasons]


def test_clean_checks_and_a_known_supplier_are_auto_approved() -> None:
    routing = route_document(report(), supplier_seen=True)

    assert routing == Routing(version=ROUTING_VERSION, route=Route.AUTO_APPROVED, reasons=[])


def test_skipped_checks_do_not_send_to_review() -> None:
    skipped = CheckResult.skipped(CheckName.PO_MATCH, "no PO number")

    assert route_document(report(skipped), supplier_seen=True).route is Route.AUTO_APPROVED


@pytest.mark.parametrize("name", list(CheckName))
def test_any_failed_check_sends_to_review_with_its_reasons(name: CheckName) -> None:
    routing = route_document(report(failed(name, "first finding", "second")), supplier_seen=True)

    assert routing.route is Route.NEEDS_REVIEW
    assert routing.reasons == [
        RoutingReason(
            code=ReasonCode.CHECK_FAILED,
            message=f"{name} failed: first finding; second",
            check=name,
        )
    ]


def test_a_missing_required_field_is_a_failed_check() -> None:
    missing = failed(CheckName.REQUIRED_FIELDS, "PO number is missing")

    routing = route_document(report(missing), supplier_seen=True)

    assert routing.reasons[0].message == "required_fields failed: PO number is missing"


def test_a_new_supplier_sends_to_review() -> None:
    routing = route_document(report(), supplier_seen=False)

    assert routing.route is Route.NEEDS_REVIEW
    assert codes(routing) == [ReasonCode.NEW_SUPPLIER]
    assert routing.reasons[0].check is None


def test_every_reason_is_listed_in_check_order_then_the_supplier() -> None:
    routing = route_document(
        report(
            failed(CheckName.DUPLICATE, "same supplier and invoice number A1 as x.pdf"),
            failed(CheckName.ARITHMETIC, "total 10.00 is not subtotal 8.00 + tax 1.00 = 9.00"),
        ),
        supplier_seen=False,
    )

    assert codes(routing) == [
        ReasonCode.CHECK_FAILED,
        ReasonCode.CHECK_FAILED,
        ReasonCode.NEW_SUPPLIER,
    ]
    assert [reason.check for reason in routing.reasons] == [
        CheckName.ARITHMETIC,
        CheckName.DUPLICATE,
        None,
    ]


def test_an_invalid_answer_goes_to_review_with_the_error() -> None:
    routing = route_document(
        None, supplier_seen=False, extraction_error="total: not a valid decimal"
    )

    assert routing.route is Route.NEEDS_REVIEW
    assert routing.reasons == [
        RoutingReason(
            code=ReasonCode.EXTRACTION_INVALID,
            message="the model's answer was not a valid invoice: total: not a valid decimal",
        )
    ]


def test_an_invalid_answer_without_an_error_message_still_says_why() -> None:
    routing = route_document(None, supplier_seen=True)

    assert routing.reasons[0].message == "the model's answer was not a valid invoice"


def test_a_routing_round_trips_through_json() -> None:
    routing = route_document(
        report(failed(CheckName.PO_MATCH, "PO PO-1 is not in the purchase orders")),
        supplier_seen=False,
    )

    stored = routing.model_dump(mode="json")

    assert stored["route"] == "needs_review"
    assert stored["reasons"][0] == {
        "code": "check_failed",
        "message": "po_match failed: PO PO-1 is not in the purchase orders",
        "check": "po_match",
    }
    assert Routing.model_validate(stored) == routing
