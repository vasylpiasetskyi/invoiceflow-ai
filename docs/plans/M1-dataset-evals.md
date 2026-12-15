# M1 task plan: Dataset and eval harness

Source of truth: `docs/PLAN.md`, section M1. This file only breaks M1 into tasks. It does not change scope.

**Done when (from PLAN.md):** `evals.run` on a perfect and a deliberately broken predictions file gives the expected numbers.

M1 builds the measuring tool before the thing it measures: a synthetic invoice dataset with known answers, and a harness that scores predictions against it. No LLM is called in M1; extraction arrives in M2.

## Decisions

1. **Synthetic data only.** Every supplier, buyer, address, tax ID and invoice is invented by the generator. Names come from small word lists combined at random, so none matches a real company by design. Reports always say "synthetic".
2. **PDF rendering with ReportLab.** Pure Python wheels (no system libraries such as Pango, so it works the same locally, in CI and in Docker), mature table layout, and a deterministic mode (`invariant=1`) that gives identical bytes for identical input.
3. **The dataset is committed.** Dataset v1 (PDFs, ground truth, master data) is generated once with a fixed seed and committed under `evals/dataset/v1/`. Evals then never depend on the renderer version at run time. A checksum manifest detects any change; a new dataset means a new version folder, never an edit of v1.
4. **Ground truth = what is printed on the document.** Extraction is scored against the values on the PDF, even when they are wrong. Injected problems (a total that does not add up, a PO that does not match) are separate labels, scored later against the checks (M4). A missing field has truth `null`.
5. **One schema for truth and predictions.** The Pydantic models for an invoice (`src/invoiceflow/extraction/schema.py`) are shared by the generator, the eval harness and, in M2, the extractor, so they cannot drift apart.
6. **Eval tooling stays out of the app image.** ReportLab and the PDF text checker go into a separate `evals` dependency group. `evals/` is a top-level package, linted and type-checked like `src/`.
7. **No fake reports.** The harness is tested on hand-made predictions, but only real model runs (M2 onwards) produce files in `evals/reports/`. Test outputs go to temporary folders.

## Tasks

Each task is one small commit. Tests ship with the code.

### T1. Invoice schema
- `src/invoiceflow/extraction/schema.py`: `Invoice` and `LineItem` with the fields from `CLAUDE.md` (supplier name, supplier tax ID, invoice number, invoice date, due date, currency, PO number, subtotal, tax, total, line items with description, quantity, unit price, amount).
- Types: `Decimal` for money and quantities, `date` for dates, ISO 4217 code for currency, optional fields for anything an invoice may omit.
- Tests: valid invoice, optional fields, rejects bad types, JSON round trip keeps `Decimal` exact.

### T2. Normalization
- `src/invoiceflow/extraction/normalize.py`: one function per kind of value, used by the harness now and by extraction in M2.
  - Dates: several printed formats (`2026-03-14`, `14.03.2026`, `03/14/2026`, `14 Mar 2026`) to `date`.
  - Amounts: currency symbols, thousand separators, and both `1,234.56` and `1.234,56` to `Decimal` with 2 places.
  - IDs (invoice number, PO number, tax ID): case and separators (spaces, dots, dashes) ignored.
  - Supplier name: case, extra spaces and punctuation ignored.
- Tests: table-driven, including ambiguous and invalid inputs (returns "not parseable", never guesses).

### T3. Master data and invoice generator
- `evals/dataset/generate.py`: from a seed, build suppliers (name, tax ID, currency, address), purchase orders (supplier, lines, amounts), and invoices that mostly match a PO.
- Variety: 2+ currencies (EUR, USD, GBP), 1-15 line items, several tax rates, number and date formats that follow the layout's locale.
- Long invoices: about 5% of documents have 25-40 lines, like a monthly statement with one line per delivery note. They can run onto a second page, where totals follow a page break: a common case in accounts payable that short invoices do not test.
- Injected problems on about 20% of documents, each labelled: `wrong_total`, `po_mismatch` (amount or quantity outside tolerance, or wrong supplier), `duplicate` (same supplier and invoice number as an earlier document), `missing_field` (a required field left off the document).
- Output per document: `<id>.pdf` and `<id>.json` (truth: the `Invoice` as printed, plus `problems` labels and `layout`). Master data: `suppliers.json`, `purchase_orders.json`.
- Tests: same seed gives identical output; totals add up on clean documents; every injected problem is present and labelled; problem share within the target range.

### T4. PDF layouts
- `evals/dataset/layouts/`: at least 4 layouts that differ in structure, not only colour: classic (header block, single table), modern (two-column header, summary box), European (comma decimals, `dd.mm.yyyy`, VAT wording), compact (dense table, totals inline). Long invoices flow onto a second page.
- Self-check: after rendering, extract the PDF text (`pypdf`) and confirm every truth value appears on the page. A failing check stops generation, so a generator bug cannot silently corrupt the dataset.
- Tests: each layout renders a short and a long invoice and passes the self-check.

### T5. Dataset v1
- Generate about 150 documents with a fixed seed into `evals/dataset/v1/`, plus `manifest.json` (dataset version, seed, generator git SHA, counts per layout, currency and problem type, SHA-256 of every file).
- `evals/dataset/v1/README.md`: what is in the dataset, that it is synthetic, and how it was generated.
- Test: manifest checksums match the committed files.

### T6. Metrics
- `evals/metrics.py`, pure functions:
  - Per field: exact match and normalized match.
  - Line items: rows matched one-to-one between prediction and truth; precision, recall and F1 on correctly matched rows.
  - Document level: share of documents with all fields correct.
  - Checks: precision and recall per problem type, from predicted problem labels.
  - Routing: share auto-approved; share of documents with a wrong extraction that were sent to review.
  - Cost per document; latency p50 and p95.
  - Wilson 95% confidence interval for every proportion.
- Metrics that a predictions file cannot support yet (no check results before M4, no routing before M5) are reported as "not available", never as 0.
- Tests: hand-computed values, Wilson against known reference values, edge cases (empty sets, all correct, all wrong).

### T7. Eval runner and report
- Predictions file format: JSON Lines, one line per document: `doc_id`, `model`, `prompt_version`, extracted `Invoice` (or `null` on failure), and optional `problems`, `route`, `cost_usd`, `latency_ms`.
- `evals/run.py`: `uv run python -m evals.run --dataset v1 --predictions <file>`: loads truth and predictions, computes all metrics grouped by model, writes a markdown report and a JSON file with the same numbers.
- Report header: date, git SHA, dataset version, model, prompt version, hardware for local runs (filled from flags or the predictions file), and the number of documents scored.
- Documents missing from the predictions count as failures, not as skipped.
- Tests (the M1 "done when"):
  - A perfect predictions file (built from truth) gives 100% on every extraction metric.
  - A deliberately broken predictions file with known errors gives the hand-computed numbers.
  - Two models in one file are reported side by side.

## Verification before calling M1 done

- [ ] ruff, mypy (`src` and `evals`), pytest all green; CI green on the branch.
- [ ] `generate.py` with the v1 seed reproduces the committed dataset (checksums match).
- [ ] The PDF self-check passes for all v1 documents.
- [ ] `evals.run` on the perfect and the broken predictions gives the expected numbers.
- [ ] No real company names or data anywhere in the dataset.

## Risks and notes

- **Over-polished layouts eat time.** Four distinct but plain layouts are enough for M1; visual variety can grow later if extraction results show a need.
- **Line-item matching rules affect the numbers.** The matching rule is documented in the report and fixed per harness version, so results stay comparable across runs.
- **Dataset size.** About 150 PDFs of a few kilobytes each; small enough to commit. If it grows past a few megabytes, move to a download step.
