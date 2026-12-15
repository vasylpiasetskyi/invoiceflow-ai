# Dataset v1

150 **synthetic** supplier invoices as PDF, each with its ground truth. Every company, address, tax ID, purchase order and amount was invented by the generator. No real invoice or company data was used. Any resemblance of a generated name to a real company is accidental.

## Contents

```
documents/inv-0001.pdf     the invoice, as an extractor sees it
documents/inv-0001.json    ground truth for that PDF
suppliers.json             supplier master data (12 suppliers)
purchase_orders.json       purchase orders the invoices refer to
manifest.json              seed, generator commit, counts, SHA-256 of every file
```

| | |
|---|---|
| Documents | 150: 120 clean, 30 with one injected problem each |
| Layouts | classic 35, compact 40, european 35, modern 40 |
| Currencies | EUR 66, USD 46, GBP 38 |
| Line items | 1 to 15 per invoice; 9 long invoices with 25 to 40 lines |
| Pages | 143 one-page, 7 two-page |
| Problems | wrong_total 8, po_mismatch 8, duplicate 7, missing_field 7 |

All numbers are from `manifest.json`.

## Ground truth

Each `documents/<id>.json` holds:

- `invoice`: the fields **exactly as printed** on the PDF, in the shared `Invoice` schema (`src/invoiceflow/extraction/schema.py`). Extraction is scored against this, even when the printed value is wrong (for example a total that does not add up). A field that is not on the document is `null`.
- `problems`: labels for injected problems, scored against the business checks, not against extraction:
  - `wrong_total`: the total is not subtotal + tax, or the subtotal is not the sum of the lines.
  - `po_mismatch`: a unit price or quantity is clearly outside the PO, or the PO belongs to another supplier.
  - `duplicate`: same supplier and invoice number as an earlier document (named in `detail`).
  - `missing_field`: one field left off the document (named in `detail`).
- `layout`, `supplier_id`, `tax_rate`: how the document was made.

## Layouts

Four layouts that differ in structure, not only in colour:

- **classic**: letterhead, details block, tax ID in the footer; `1,234.56`, `14 March 2026`.
- **modern**: title block, horizontal key-facts strip, numbered rows, summary box; ISO dates.
- **european**: address window, net/VAT/gross wording, `1.234,56 €`, `14.03.2026`; the currency is shown only as `€`.
- **compact**: small type, facts on one line, dense grid; `Mar 14, 2026`.

Every invoice also shows the buyer's name and VAT number, which an extractor must not confuse with the supplier's.

## How it was made

```
uv run python -m evals.dataset.build --version v1 --seed 1 --count 150
```

The build runs only from a clean git tree, and `manifest.json` names the commit. Before anything is written, each PDF's text is read back with pypdf and checked to contain every ground-truth value.

Check the files against the manifest:

```
uv run python -m evals.dataset.build --version v1 --verify
```

The test suite also regenerates v1 and compares checksums, so a generator change that would alter v1 is caught. **v1 is never edited.** A changed dataset is a new folder (`v2`), and reports name the version they used.

## Limitations

- Text-based PDFs only: no scans, photos, handwriting or rotated pages.
- English labels and one font family (Helvetica).
- Four layouts from one generator. Real supplier invoices vary far more, so scores on this dataset are an upper bound, not a prediction of accuracy on real invoices.
- Small sample: per-layout and per-problem counts are small, so reports give confidence intervals.
