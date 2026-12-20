"""Run the business checks over a dataset, the same code the worker runs.

The checks see each run's extracted invoices in document order, so a duplicate sees the
earlier original, as it would after uploads in that order. The vendor master and
purchase orders come from the dataset files. A fixed reference date per dataset keeps
the date checks from changing with the calendar.

Failed checks become the prediction's `problems`, which `evals.metrics` scores against
the injected problems. `date_sanity` has no injected problem; its flags are counted
and listed as false alarms.

With routing, each document is also routed by the worker's rules (`route_document`),
which fills the prediction's `route` for the routing metrics.
"""

from collections import Counter, defaultdict
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from datetime import date
from pathlib import Path

from evals.dataset.models import DocumentTruth, ProblemKind
from evals.predictions import Prediction
from invoiceflow.checks import (
    CHECKS_VERSION,
    CheckContext,
    CheckName,
    CheckReport,
    CheckSettings,
    KnownInvoice,
    Outcome,
    PurchaseOrderInfo,
    PurchaseOrderLineInfo,
    SupplierInfo,
    VendorMaster,
    invoice_keys,
    run_checks,
)
from invoiceflow.extraction.schema import Invoice
from invoiceflow.masterdata.importer import read_master_data
from invoiceflow.review import ReasonCode, Routing, route_document

# Which check is meant to catch which injected problem.
CHECK_PROBLEM: dict[CheckName, ProblemKind] = {
    CheckName.REQUIRED_FIELDS: ProblemKind.MISSING_FIELD,
    CheckName.ARITHMETIC: ProblemKind.WRONG_TOTAL,
    CheckName.PO_MATCH: ProblemKind.PO_MISMATCH,
    CheckName.DUPLICATE: ProblemKind.DUPLICATE,
}

# Shortly after the newest invoice date of the dataset, as if each invoice were checked
# soon after it arrived.
REFERENCE_DATES: dict[str, date] = {"v1": date(2026, 7, 1)}

GROUND_TRUTH = "ground truth"


@dataclass(frozen=True)
class ChecksSetup:
    version: str
    reference_date: date
    settings: CheckSettings

    def to_dict(self) -> dict[str, str]:
        return {
            "version": self.version,
            "reference_date": self.reference_date.isoformat(),
            **{name: str(value) for name, value in asdict(self.settings).items()},
        }


@dataclass(frozen=True)
class Flag:
    """One way the checks disagree with the labels on one document."""

    doc_id: str
    kind: str  # "missed" or "false alarm"
    problem: str  # the problem kind, or the check name for date_sanity
    detail: str  # the injected problem's detail, or the check's reasons


@dataclass(frozen=True)
class CheckedRun:
    label: str
    # With `problems` filled from the failed checks, and `route` when routing ran.
    predictions: list[Prediction]
    flags: list[Flag]
    date_alarms: int
    # Routing only: documents per reason ("check_failed: arithmetic", "new_supplier"),
    # and invoices with an injected problem that were auto-approved anyway.
    reasons: Counter[str]
    problems_auto_approved: list[str]


def dataset_vendor(dataset_dir: Path) -> VendorMaster:
    data = read_master_data(dataset_dir / "suppliers.json", dataset_dir / "purchase_orders.json")
    return VendorMaster(
        (
            SupplierInfo(supplier.code, supplier.name, supplier.tax_id, supplier.currency)
            for supplier in data.suppliers
        ),
        (
            PurchaseOrderInfo(
                order.po_number,
                order.supplier_code,
                order.currency,
                tuple(
                    PurchaseOrderLineInfo(line.description, line.quantity, line.unit_price)
                    for line in order.lines
                ),
            )
            for order in data.purchase_orders
        ),
    )


def check_invoices(
    truths: Sequence[DocumentTruth],
    invoices: dict[str, Invoice | None],
    context: CheckContext,
) -> dict[str, CheckReport]:
    """Check each document's invoice in dataset order. Documents without an invoice
    (failed extraction) get no report and are never seen by later duplicates."""
    reports: dict[str, CheckReport] = {}
    seen: list[KnownInvoice] = []
    for truth in truths:
        invoice = invoices.get(truth.doc_id)
        if invoice is None:
            continue
        doc_context = CheckContext(
            today=context.today,
            settings=context.settings,
            vendor=context.vendor,
            earlier=tuple(seen),
            document_id=truth.doc_id,
        )
        reports[truth.doc_id] = run_checks(invoice, doc_context)
        seen.append(KnownInvoice(truth.doc_id, truth.doc_id, invoice_keys(invoice, context.vendor)))
    return reports


def apply_checks(
    truths: Sequence[DocumentTruth],
    predictions: Sequence[Prediction],
    context: CheckContext,
    *,
    routing: bool = False,
) -> list[CheckedRun]:
    """One checked run per model and prompt version, in the order they first appear."""
    groups: dict[tuple[str, str], list[Prediction]] = defaultdict(list)
    for prediction in predictions:
        groups[(prediction.model, prediction.prompt_version)].append(prediction)
    return [
        _checked(f"{model} (prompt {prompt})", truths, group, context, routing=routing)
        for (model, prompt), group in groups.items()
    ]


def ground_truth_run(
    truths: Sequence[DocumentTruth], context: CheckContext, *, routing: bool = False
) -> CheckedRun:
    """The checks on the printed values: what the check logic alone gets right."""
    predictions = [
        Prediction(
            doc_id=truth.doc_id,
            model=GROUND_TRUTH,
            prompt_version=CHECKS_VERSION,
            invoice=truth.invoice,
        )
        for truth in truths
    ]
    return _checked(GROUND_TRUTH, truths, predictions, context, routing=routing)


def _checked(
    label: str,
    truths: Sequence[DocumentTruth],
    predictions: Sequence[Prediction],
    context: CheckContext,
    *,
    routing: bool,
) -> CheckedRun:
    by_doc = {prediction.doc_id: prediction for prediction in predictions}
    reports = check_invoices(truths, {doc_id: p.invoice for doc_id, p in by_doc.items()}, context)
    checked: list[Prediction] = []
    flags: list[Flag] = []
    date_alarms = 0
    reasons: Counter[str] = Counter()
    problems_auto_approved: list[str] = []
    seen_suppliers: set[str] = set()
    for truth in truths:
        prediction = by_doc.get(truth.doc_id)
        if prediction is None:
            continue
        report = reports.get(truth.doc_id)
        failed = (
            {r.name: r for r in report.results if r.outcome is Outcome.FAILED} if report else {}
        )
        flagged = [CHECK_PROBLEM[name] for name in failed if name in CHECK_PROBLEM]
        update: dict[str, object] = {"problems": flagged}
        if routing:
            route = _route(prediction, report, context, seen_suppliers)
            update["route"] = route.route if isinstance(route, Routing) else route
            if isinstance(route, Routing):
                reasons.update(_reason_key(reason.code, reason.check) for reason in route.reasons)
            if truth.problems and update["route"] == "auto_approved":
                problems_auto_approved.append(truth.doc_id)
        checked.append(prediction.model_copy(update=update))

        injected = {problem.kind: problem.detail for problem in truth.problems}
        for name, kind in CHECK_PROBLEM.items():
            if kind in injected and name not in failed:
                flags.append(Flag(truth.doc_id, "missed", kind.value, injected[kind]))
            elif name in failed and kind not in injected:
                flags.append(
                    Flag(truth.doc_id, "false alarm", kind.value, "; ".join(failed[name].reasons))
                )
        if CheckName.DATE_SANITY in failed:
            date_alarms += 1
            found = "; ".join(failed[CheckName.DATE_SANITY].reasons)
            flags.append(Flag(truth.doc_id, "false alarm", CheckName.DATE_SANITY.value, found))
    return CheckedRun(label, checked, flags, date_alarms, reasons, problems_auto_approved)


def _route(
    prediction: Prediction,
    report: CheckReport | None,
    context: CheckContext,
    seen_suppliers: set[str],
) -> Routing | str:
    """The worker's routing for one document; "failed" when the worker would fail it.

    A supplier counts as seen after its first document in the run, as if a reviewer
    approved that one. Without an invoice: an answer that failed validation goes to
    review, like in the worker; any other failure (the LLM server, the file) fails.
    """
    if prediction.invoice is None or report is None:
        if not prediction.validation_problems:
            return "failed"
        return route_document(None, supplier_seen=False, extraction_error=prediction.error)
    key = invoice_keys(prediction.invoice, context.vendor).supplier_key
    routed = route_document(report, supplier_seen=key is not None and key in seen_suppliers)
    if key is not None:
        seen_suppliers.add(key)
    return routed


def _reason_key(code: ReasonCode, check: CheckName | None) -> str:
    return f"{code}: {check}" if check else str(code)
