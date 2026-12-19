# M5 task plan: review and audit

Source of truth: `docs/PLAN.md`, section M5. This file only breaks M5 into tasks. It does not change scope.

**Done when (from PLAN.md):** review works end to end from Postman and routing metrics are reported.

M5 turns check results into a decision. After extraction and checks, the worker routes every document: `auto_approved`, or `needs_review` with the reasons listed. An admin works through the review queue: corrects fields, then approves or rejects. Every state change is written to an audit log, which the detail endpoint shows. The eval report gets the routing metrics: the share auto-approved and the share of wrong extractions caught.

## Decisions

1. **Statuses.** A document goes `queued` -> `processing` -> `auto_approved` or `needs_review` -> `approved` or `rejected`. `failed` stays for documents that could not be processed (no text layer, missing file, retries used up). `extracted` is removed: the migration moves existing `extracted` documents to `needs_review` with the reason "processed before routing existed", so nothing old is approved without a person.
2. **Routing rules** (from `CLAUDE.md`), as a pure function `route(extraction, checks, supplier_seen) -> Routing(route, reasons)`. A document goes to review when:
   - the model's answer failed validation after the retry (`extraction_invalid`). Today this marks the document `failed`; from M5 it goes to review instead, so a person can type the fields in. `failed` is left for problems with the file or the infrastructure;
   - any check failed (`check_failed`, one reason per failed check, with the check's own reasons). A missing required field is a failed `required_fields` check;
   - the supplier is seen for the first time (`new_supplier`): no earlier `approved` or `auto_approved` document of the tenant has the same supplier key.
   Every other document is `auto_approved`. A reason is `{code, message}`, so the API, the UI and the evals can count reasons by code. The routing result is stored as JSONB on the extraction next to `checks`, with a `ROUTING_VERSION` id.
3. **Not in M5: the re-check rule.** `CLAUDE.md` also lists "low agreement across a cheap re-check". That needs a second LLM call per document and its own measurement, and PLAN.md M8 already lists "a re-check pass" as the measured improvement attempt. See open question 1.
4. **Corrections.** `POST /documents/{id}/corrections` takes header fields to change and, optionally, the whole list of line items. Each changed field is stored as a row in `corrections` (field, old value, new value, user, time): this is what evals and the audit read. The corrected invoice is saved as a new row in `extractions` with `source = review` (no tokens or cost), and the checks run again on it, under the same duplicate lock. The latest extraction is always what the API shows, so the reviewer sees at once whether a correction cleared a check. The model's extraction is never changed.
5. **Approve and reject.** `POST /documents/{id}/approve` and `POST /documents/{id}/reject` (`reason` required). Admin only; a viewer gets `403`. Both work only from `needs_review`; otherwise `409` with the current status. Approve is allowed while checks still fail (a person may know better), but the audit event records which checks were failing. The status change is a conditional `UPDATE ... WHERE status = 'needs_review'`, so two reviewers acting at once give one success and one `409`.
6. **Review queue.** `GET /review` lists `needs_review` documents of the tenant, oldest first (first in, first out), each with its reasons, with the same keyset pagination as the document list. `GET /documents?status=needs_review` keeps working.
7. **Audit log.** An append-only table `audit_events` (tenant, document, actor user or `null` for the worker, action, status before and after, details as JSONB, time). It is written in the same transaction as the change it records: upload, processing started, routed, retry, failed, correction, approved, rejected. The repository has no update or delete for it. `GET /documents/{id}` returns the document's events, oldest first.
8. **Evals.** `evals.run --routing` runs the checks and then the routing rules over each run's invoices in document order, and fills each prediction's `route`. The report already has the routing metrics (share auto-approved, share of wrong extractions caught, share of auto-approved that were wrong); they are filled for the first time. A supplier counts as seen after its first document in the run, as if a reviewer approved it; the report says so. The ground truth gets the same routing for comparison. Reasons are counted by code.

## Tasks

Each task is one small commit. Tests ship with the code. Integration tests use a real Postgres in Docker; unit tests never call a real LLM.

### T1. Routing rules
- `src/invoiceflow/review/routing.py`: `Route`, `RoutingReason(code, message)`, `Routing`, `ROUTING_VERSION`, `route(...)`.
- Unit tests: a clean invoice from a known supplier is auto-approved; each rule alone sends it to review with its reason; several rules give several reasons; an invalid answer goes to review, not to `failed`.

### T2. Statuses, audit log and routing in the worker
- Migration: new statuses, `extracted` -> `needs_review` with a reason, `audit_events` table, `routing` and `source` columns on `extractions`.
- Worker: after the checks, route and set the status in the same transaction; audit events for processing, routed, retry and failed. Upload writes the first event.
- Integration tests: a clean invoice from a seen supplier is auto-approved; a failed check and a new supplier go to review with their reasons; an invalid answer goes to review; every change leaves one audit event with the right before and after status.

### T3. Review API
- `GET /review`, `POST /documents/{id}/corrections`, `/approve`, `/reject`; the detail endpoint gains `routing` and `audit`; the list and exports gain the route.
- Integration tests: a correction stores its field rows, makes a new extraction, re-runs the checks and can clear one; approve and reject only from `needs_review` (`409` otherwise); a viewer gets `403`; two approvals at once give one `200` and one `409`; another tenant's document is `404` for every review endpoint; each action leaves its audit event with the user.

### T4. Routing metrics in the eval report
- `evals.run --routing`; reasons counted by code; the ground truth row.
- Unit tests on hand-made predictions with known routes.
- Run on the committed predictions of both local models; commit the report.

### T5. Postman and README
- Folders 1-4 (CI, no worker): approve and reject on a document that is not in review are `409`; a viewer's approve is `403`.
- A new folder (needs the worker): the wrong-total invoice from folder 6 is in the review queue with the `arithmetic` reason; correct the total; the check passes; approve; the audit trail shows each step. It handles a second run against the same stack (the document is already approved).
- Folder 5 and 6 expect the new statuses.
- README: review flow, statuses, the routing metrics from the committed report.

### T6. Verification
- Full flow from Postman against `docker compose up` with local Qwen: upload, auto-approve or review, correct, approve, audit trail.
- Tick the M5 boxes in PLAN.md.

## Verification before calling M5 done

- [ ] ruff, mypy, pytest green; CI green on the branch, including Newman; no test calls a real LLM.
- [ ] Every routing rule unit tested alone and in combination.
- [ ] Integration tests prove: routing stored with its reasons, review actions only by admins and only from `needs_review`, concurrent approvals safe, corrections stored and re-checked, one audit event per change, no cross-tenant access to any review endpoint.
- [ ] Report with the share auto-approved and the share of wrong extractions caught, per local model and on the ground truth, committed in `evals/reports/`.
- [ ] Review end to end from Postman.

## Open questions

1. **Re-check rule.** Leave "low agreement across a cheap re-check" to M8 (it is an LLM call per document and the M8 improvement attempt), and note that in PLAN.md M5 with the reason. The alternative is to build it in M5 and measure it now.
2. **Invalid answers go to review**, not to `failed`, as `CLAUDE.md` says ("retry once with the validation error, then mark the document for review"). A person then types the fields in through corrections.
3. **The corrected invoice as a new extraction row** (`source = review`), rather than a separate table for the corrected invoice. It reuses the checks, duplicate keys and "latest extraction" logic; the `corrections` rows keep the field-level record.

## Risks and notes

- **New supplier rule and the demo.** Every supplier's first invoice goes to review. On dataset v1 that adds up to 12 of 150 documents (some already fail a check), and the report shows it. In the demo, the seed step approves one invoice per supplier, or imports suppliers as already seen; decided in M6.
- **Approving with failing checks.** Allowed on purpose, and recorded in the audit event. A stricter rule (no approval while a check fails) is a one-line change if wanted.
- **Audit log is append-only by code**, not by database permissions: the app uses one database role. A trigger or a separate role is what production would add.
- **Scope.** If M5 runs long, the first cut is line-item corrections (header fields stay); the review queue endpoint can fall back to `GET /documents?status=needs_review`.
