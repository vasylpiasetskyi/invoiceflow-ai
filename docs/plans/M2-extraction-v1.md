# M2 task plan: Extraction v1 and first quality report

Source of truth: `docs/PLAN.md`, section M2. This file only breaks M2 into tasks. It does not change scope.

**Done when (from PLAN.md):** report v1 is committed with real numbers for both local models side by side, including cost and latency. The hosted model run moved to M8 (see PLAN.md).

M2 is the first real extraction: PDF text goes to an LLM, the answer is validated against the `Invoice` schema, and the batch runner writes a predictions file that the M1 harness scores. The extractor is a library function in `src/invoiceflow/extraction/`; the API and worker that call it come in M3. Checks and routing are not part of M2, so the report shows them as not available.

## Decisions

1. **PDF text with pypdf, layout mode.** pypdf is pure Python and already reads back every dataset PDF in the self-check. Layout mode keeps table columns on one line, which helps line items. pypdf moves from the `evals` group to the app dependencies. Text PDFs only; scans are out of scope.
2. **The model sees text, not images.** Text is cheaper, works with every provider including small local models, and matches the text-PDF scope. Vision input can be compared in a later milestone.
3. **Provider interface, three implementations.** `OpenAICompatibleProvider` (Ollama by default, any OpenAI-compatible server), one hosted provider, and `FakeProvider` that replays recorded responses for tests. The provider returns text plus usage (input and output tokens, latency); it knows nothing about invoices.
4. **Structured output via JSON schema.** The JSON schema of the model's output is sent with every request where the server supports it (Ollama and hosted APIs do). The answer is always validated with Pydantic anyway; the schema request reduces failures but is never trusted.
5. **An answer model, then normalization.** The model answers in an `Answer` object with names that leave no room for guessing (`tax_amount`, `supplier_vat_id`), every field required and nullable. Amounts are JSON numbers: a first test with string amounts got "VAT" and "20%" in the tax field, and a schema-enforcing server cannot produce a word where a number belongs. The JSON is parsed straight into `Decimal`. Dates are strings (ISO requested) with the M1 date parser as a fallback; an ambiguous date is an error for the retry, never a guess.
6. **One retry, then failed.** If the answer is not valid JSON or does not validate, the extractor sends one follow-up with the validation error. A second failure gives `invoice = null`, counted as a failed extraction (and, from M5, sent to review).
7. **Prompts are versioned files.** `src/invoiceflow/prompts/extraction/v1.md`, inside the package so the image ships them, with its version id stored in every prediction. A prompt change is a new file and a new report, never an edit of v1.
8. **Cost from a committed price table.** Tokens times price per million tokens, from `src/invoiceflow/llm/prices.toml` with the date the prices were checked. Local models cost 0, with hardware named in the report.
9. **Predictions files are committed** under `evals/runs/`, next to the reports that score them, so every number can be recomputed without calling a model.
10. **Qwen thinking mode off for v1.** With thinking on, `qwen3.5:4b` spent a 2000-token output budget on reasoning and returned no answer; with `reasoning_effort: none` it answered in under a second. Extraction is a lookup task. Turning thinking on is a candidate experiment for a later report.
11. **Ollama context of 8192 tokens.** Ollama's default context is 4096 tokens, shared by input and output. In the first smoke run a 36-line invoice needed 2177 input and 2466 output tokens and was cut off; with 8192 it was extracted exactly. The largest v1 invoice (40 lines) with one retry needs about 8000. The server setting is `OLLAMA_CONTEXT_LENGTH`, because the OpenAI-compatible API cannot set it per request; every local run records the context the server used.

## Tasks

Each task is one small commit. Tests ship with the code. Unit tests never call a real LLM.

### T1. PDF text extraction
- `src/invoiceflow/extraction/pdf_text.py`: bytes in, text out, page by page with page markers; rejects files that are not PDF or have no text layer (clear error, not an empty string).
- Move `pypdf` to the app dependencies.
- Tests: every v1 layout gives text that contains all truth values (reusing the dataset self-check); a two-page invoice keeps its page order; a non-PDF and an image-only PDF raise the right errors.

### T2. LLM layer
- `src/invoiceflow/llm/`: `Provider` protocol, `LLMResponse` (text, model, input and output tokens, latency), errors (unreachable, timeout, refused, rate limited).
- `OpenAICompatibleProvider` over the `openai` SDK (base URL, model, key from settings; JSON schema response format; timeout and no hidden retries).
- Hosted provider: the OpenAI API, through the same class. Two kinds differ in one parameter: `openai_compatible` sends `max_tokens` (Ollama ignores `max_completion_tokens`), `openai` sends `max_completion_tokens` (newer OpenAI models reject `max_tokens`).
- `FakeProvider`: replays responses from JSON fixtures; records what it was asked.
- `prices.toml` and `cost_usd(model, usage)`; unknown model gives "not available", never 0.
- The per-call log line (model, prompt version, tokens, cost, latency, outcome) is written by the extractor in T3, which knows the prompt version and the cost.
- Settings: provider choice and model per provider; `.env.example` updated; no key is required for the local default.
- Tests: fake provider; OpenAI-compatible provider against a mocked HTTP transport (request shape, usage parsing, error mapping); cost table.

### T3. Prompt v1 and extractor
- `src/invoiceflow/prompts/extraction/v1.md`: task, field definitions (supplier is the seller, not the buyer; total is the amount due including tax), output rules (ISO dates, plain numbers, `null` when a field is not on the document, never invent).
- `src/invoiceflow/extraction/extractor.py`: `extract(pdf_text, provider, prompt) -> ExtractionResult` with the `Invoice` (or `None`), attempts, usage, cost, latency, and the error when it failed.
- `RawInvoice` and its conversion to `Invoice` with the normalizers.
- Tests with the fake provider: valid answer; answer in a code fence; invalid JSON then a fixed answer; two invalid answers give a failed result with the error; European numbers and dotted dates normalized; ambiguous date becomes `null`; usage and cost summed over both attempts.

### T4. Batch runner
- `evals/extract.py`: `uv run python -m evals.extract --dataset v1 --out evals/runs/<name>.jsonl`, with LLM settings from `.env` or `--env-file`, and `--model` to override the model.
- Writes one `Prediction` per document as it goes, so a stopped run resumes where it left off; never overwrites a finished file. Each prediction also keeps attempts, tokens and the failure reason for the error analysis.
- Run details go to `<name>.meta.json`: dataset, model, prompt version, provider settings, commits, start and finish time, and hardware for local runs (CPU, GPU, RAM). A resume with other settings is refused. `evals.run` takes the hardware from this file.
- `--limit N` for smoke runs on the first N documents; `--max-cost USD` stops a hosted run at a spending limit. The run ends with a summary that estimates the cost of the full dataset.
- A provider error on one document (timeout, bad request, empty answer) is recorded as a failed extraction and the run continues. Errors that would fail every document (server down, bad key, rate limit or no credits) stop the run, and a resume retries that document.
- Tests: full run over a few dataset documents with the fake provider gives a predictions file that `evals.run` accepts; resume skips finished documents; a provider error on one document is recorded and the run continues; finished runs, foreign files and changed settings are refused; the spending limit stops the run.

### T5. Local runs
- Smoke run with `--limit 10` on both sizes; fix prompt or code problems found, before any full run.
- Full runs on dataset v1 with `qwen3.5:4b` and `qwen3.5:9b` through Ollama. Predictions committed in `evals/runs/`.

### T6. Hosted run (moved to M8)
- Moved to M8 by a scope change in PLAN.md. When it runs: a smoke run with `--limit 10` and `--max-cost`, then the expected cost for 150 documents from the measured tokens, before the full run. The API key lives only in a local, git-ignored env file.

### T7. Error analysis
- `evals/analyze.py`: per document and model, which fields and rows are wrong, with truth and predicted values side by side; the 10 worst documents per model; counts by error type (wrong value, missing value, invented value, line rows missing or extra, failed extraction).
- The causes (for example "took the buyer's VAT ID", "read a European number wrong") are written by hand in the report, from the tool's output, not guessed by a model.
- Tests: error types on hand-made predictions.

### T8. Quality report v1
- `evals.run` over the two local predictions files; report v1 committed in `evals/reports/` with the error analysis section.
- README: key metrics table that links to the report, naming dataset v1 (synthetic) and each model.
- Tag `v0.1.0` on the commit that adds report v1, after review.

## Verification before calling M2 done

- [x] ruff, mypy, pytest green; CI green on the branch; no test calls a real LLM.
- [x] Report v1 committed with both local models side by side, including cost and latency.
- [x] Every number in the README comes from report v1.
- [x] The predictions files in `evals/runs/` reproduce report v1 with `evals.run`.
- [x] No API key in logs, commits or reports, and no invoice text in logs. Reports show field values from the synthetic invoices only where they are wrong.

## Open questions

1. **Which OpenAI model?** Chosen before the hosted run in M8. The smoke run measures tokens first, so the full-run cost is known before it starts.
2. **Is a 6 GB GPU enough for `qwen3.5:9b`?** It may run partly on the CPU. That is acceptable for an eval run; the report states the hardware and the measured latency.

## Risks and notes

- **Small models break JSON.** The schema request, the retry and normalization exist for this; the failure rate is itself a reported number.
- **Long invoices.** Two-page invoices with 40 lines give long prompts and outputs; local models may cut them off. Output token limits are set high enough, and truncation is a reported cause, not hidden.
- **Prompt overfitting.** Tuning the prompt on dataset v1 and then scoring on v1 inflates numbers. Prompt v1 is written from the field definitions, and only the 10-document smoke run is used to fix obvious problems; the report says so.
