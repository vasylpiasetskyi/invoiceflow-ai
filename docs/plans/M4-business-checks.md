# M4 task plan: business checks

Source of truth: `docs/PLAN.md`, section M4. This file only breaks M4 into tasks. It does not change scope.

**Done when (from PLAN.md):** checks are unit tested and their recall on injected problems is in a committed report.

M4 adds business checks after extraction: arithmetic, required fields, date sanity, PO match and duplicate detection. Each check gives a typed result with a reason a person can read. The worker runs the checks on every successful extraction and stores the results. The document detail endpoint and Postman show them. The eval report gets check precision and recall on the injected problems of dataset v1. Routing an invoice to auto-approval or review on the results is M5; in M4 a document still ends as `extracted` or `failed`.

## Decisions

1. **Checks are pure functions.** A check takes the extracted `Invoice` and a context object and returns a `CheckResult`. It does no I/O. The context holds what the check needs: tolerances, the reference date, the vendor master, purchase orders and earlier invoices. The worker builds the context from the database, the eval builds it from the dataset files. Both run exactly the same check code.
2. **Typed results.** `CheckResult(name, outcome, reasons)`. `name` is one of `required_fields`, `arithmetic`, `date_sanity`, `po_match`, `duplicate`. `outcome` is `passed`, `failed` or `skipped` (a check that cannot run, for example PO match without a PO number, says why it skipped). `reasons` lists every finding, for example `["line 2 unit price 253.06 is 10.0% above the PO price 230.05"]`. A `CHECKS_VERSION` id is stored with the results, like the prompt id.
3. **What each check does.**
   - `required_fields`: supplier name, supplier tax ID, invoice number, invoice date, due date, currency, PO number and total must be present. In this demo every invoice needs a PO, as many accounts payable teams require.
   - `arithmetic`: each line's quantity x unit price equals its amount, the lines sum to the subtotal, and subtotal + tax equals the total, each within a rounding tolerance (`CHECK_AMOUNT_TOLERANCE`, default 0.01). No amount has more decimals than its currency (2, or the ISO 4217 minor unit): an amount like 222.075 is a misread even when the sums agree. Unit prices may have more.
   - `date_sanity`: the invoice date is not after the reference date, is not older than a limit, and the due date is not before the invoice date and not more than a limit after it. Limits come from config.
   - `po_match`: the PO exists for this tenant; its supplier is the invoice's supplier (matched in the vendor master by tax ID, then by normalized name); the invoice's supplier tax ID, if present, is the vendor master's (a model may read the buyer's tax ID as the supplier's); the currency is the same; every invoice line matches a PO line by normalized description; billed quantity and unit price are not above the PO by more than their tolerances (`PO_QUANTITY_TOLERANCE_PERCENT`, `PO_PRICE_TOLERANCE_PERCENT`). Lower quantities (partial delivery) and lower prices pass. Billing one PO across several invoices is not tracked. There is no separate total rule: every line must be on the PO within the tolerances, and `arithmetic` makes the subtotal the sum of the lines, so the invoice cannot exceed the PO by more than the line tolerances allow.
   - `duplicate`: another document of the tenant has the same supplier and the same normalized invoice number (exact duplicate), or the same supplier, the same total and an invoice date within `DUPLICATE_DATE_WINDOW_DAYS` (near duplicate). The reason names the other document. Only the later of a pair is flagged.
4. **Master data in the database.** New tenant-owned tables `suppliers`, `purchase_orders` and `purchase_order_lines`, with the same composite foreign keys as M3. They are loaded with `invoiceflow import-master-data --tenant ... --suppliers FILE --purchase-orders FILE`, in the dataset's JSON format. A supplier has a `code`, the tenant's own vendor number, which purchase orders refer to. The import is idempotent: it updates by supplier code and PO number. There are no master data endpoints in M4.
5. **Storage of results.** The results go into a JSONB `checks` column on `extractions`, next to the invoice they were computed from, validated with Pydantic on the way in and out. A re-run makes a new extraction with its own checks. For the duplicate lookup, `extractions` also gets indexed columns `supplier_key`, `invoice_number_key`, `total` and `invoice_date` (normalized), so the check does not scan JSON. Purchase orders get a normalized `po_key`, so the worker loads only the PO an invoice names, however it is written.
6. **Duplicates and concurrent workers.** Two workers could process an invoice and its duplicate at the same time, and each would miss the other. The duplicate check therefore runs inside the transaction that saves the extraction, after a transaction-level advisory lock on (tenant, supplier key); per supplier rather than per invoice number, because a near duplicate has a different number. The second of the two waits for the first to commit, then sees it.
7. **API.** `GET /documents/{id}` returns `checks` as `{version, results}` (`null` while there is no extraction, or when it failed). The CSV and JSON exports get a `failed_checks` column or field with the names of the failed checks.
8. **Evals.** `evals.run` gets `--checks`: it runs the checks over each prediction's invoice, in document order (so a duplicate sees its earlier original), with the dataset's vendor master and purchase orders and a fixed reference date, and fills `problems` from the failed checks (`arithmetic` -> `wrong_total`, `po_match` -> `po_mismatch`, `duplicate` -> `duplicate`, `required_fields` -> `missing_field`). `date_sanity` has no injected problem; its flags are counted and listed as false alarms. The checks also run on the ground truth invoices: that row measures the check logic alone, and the model rows show what extraction errors do to it. No LLM is called; the committed predictions of both local models are reused.

## Tasks

Each task is one small commit. Tests ship with the code. Integration tests use a real Postgres in Docker; unit tests never call a real LLM.

### T1. Master data
- Models and a migration for `suppliers`, `purchase_orders`, `purchase_order_lines`; a tenant-scoped repository.
- `invoiceflow import-master-data`, idempotent.
- Tests: import twice gives the same rows; a PO of another tenant is never found; a PO whose supplier is unknown is refused.

### T2. Check framework and the simple checks
- `src/invoiceflow/checks/`: `CheckResult`, `CheckContext`, `CHECKS_VERSION`, `run_checks`.
- `required_fields`, `arithmetic`, `date_sanity`; tolerances and limits in settings and `.env.example`.
- Unit tests, table-driven: each check passes on a clean invoice and fails with the expected reason on each kind of break, rounding edge cases included.

### T3. PO match and duplicate checks
- `po_match` and `duplicate` as pure functions over the context.
- Unit tests: unknown PO, PO of another supplier, other currency, a line not on the PO, quantity and price over and under tolerance, supplier matched by name when the tax ID is wrong, and that wrong tax ID reported; exact and near duplicates, the same document not matching itself.

### T4. Checks in the worker and the API
- Migration: `checks` and the duplicate lookup columns on `extractions`.
- The worker builds the context, takes the advisory lock, runs the checks and stores them with the extraction in one transaction.
- `checks` in the detail endpoint; `failed_checks` in the exports.
- Integration tests: an invoice with a wrong total is stored with a failed `arithmetic` check; a duplicate is flagged and names the original; two duplicates processed at the same time give exactly one flag; checks of another tenant's data are never used.

### T5. Check metrics in the eval report
- `evals.run --checks`, the truth row, the date sanity false alarms, the reference date and checks version in the report.
- Unit tests on hand-made predictions with known flags.
- Run on the committed predictions of both local models; commit the report.

### T6. Postman and README
- `run-newman.sh` loads the dataset's master data for its tenants.
- Folder 5 checks that `checks` is present on the extracted invoice. A new folder uploads a dataset invoice with an injected wrong total and checks the failed `arithmetic` result and its reason (local, needs the worker).
- README: checks section and the new metrics, numbers only from the committed report.

### T7. Verification
- Full flow from Postman against `docker compose up` with local Qwen: a clean invoice passes every check, the wrong-total invoice fails `arithmetic`.
- Tick the M4 boxes in PLAN.md.

## Verification before calling M4 done

- [x] ruff, mypy, pytest green; CI green on the branch, including Newman; no test calls a real LLM.
- [x] Every check unit tested on passing and failing cases.
- [x] Integration tests prove: results stored with the extraction, duplicates flagged under concurrency, no cross-tenant master data.
- [x] Report with check precision and recall per problem kind, on truth and per local model, committed in `evals/reports/`.
- [x] Checks visible in the API and Postman.

## Open questions

1. **PO number required.** The plan treats a missing PO number as a failed `required_fields` check, because the dataset injects it as a problem and many AP teams require a PO. Non-PO invoices (utilities, subscriptions) would need a per-supplier exception; that is out of scope.
2. **Results as JSONB on `extractions`** rather than a `check_results` table. Simpler, and the results belong to one extraction. A table is easy to add later if the UI needs to filter documents by failed check.

## Risks and notes

- **Extraction errors become check errors.** For example, a misread supplier tax ID can make `po_match` fail on a clean invoice. The truth row in the report separates check logic from extraction quality, so both are visible.
- **Small sample.** Each problem kind has 7 or 8 documents in dataset v1; recall per kind gets a Wilson interval and is reported as such.
- **Reference date.** Date checks depend on "today". The eval uses a fixed reference date named in the report, so results do not change with the calendar.
- **Scope.** If M4 runs long, the first cut is the near-duplicate rule; exact duplicates, which the dataset injects, stay.
