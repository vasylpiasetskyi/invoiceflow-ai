# InvoiceFlow AI: plan

A milestone is done only when every done criterion holds and CI is green. Check off criteria in this file as they are met.

Order: API first (tested with Postman), UI later. Local LLM by default (Ollama + Qwen), hosted model for comparison. Deploy target not chosen; keep everything env-configured.

If a milestone grows well beyond its scope, cut scope rather than slide the whole plan.

## M0. Skeleton

- [x] `uv` project, `src/invoiceflow` package, ruff, mypy strict, pytest configured
- [x] Docker Compose: Postgres + MinIO + api; app reaches Ollama on the host (`host.docker.internal`, `host-gateway` on Linux)
- [x] Settings from env (pydantic-settings), `.env.example` with the local Ollama + Qwen defaults
- [x] `/health` (process) and `/ready` (DB, storage, LLM endpoint reachable)
- [x] Alembic with an empty first migration, run as a separate command
- [x] GitHub Actions: lint, types, tests on push and PR
- [x] `.gitignore`, MIT license, README stub stating it is a reference implementation in progress

Done when: fresh clone, `docker compose up`, `/ready` returns ok with Ollama running, CI green.

## M1. Dataset and eval harness

- [x] Ground truth schema (Pydantic) for the fields in `CLAUDE.md`
- [x] Generator: at least 4 layouts, 2+ currencies, 1-15 line items plus about 5% long invoices (25-40 lines, can run onto a second page), renders PDF plus JSON truth
- [x] Injected problems with labels: wrong total, PO mismatch, duplicate, missing field (about 20% of docs)
- [x] Dataset v1: about 150 documents, fixed seed, plus a small PO and supplier master table
- [x] `evals/run.py` computes all metrics in `CLAUDE.md` from a predictions file, grouped by model; tested on hand-made predictions
- [x] Report template (markdown) with date, git SHA, dataset version, model, prompt version, hardware for local runs

Done when: `evals.run` on a perfect and a deliberately broken predictions file gives the expected numbers.

## M2. Extraction v1 and first quality report

- [x] PDF text extraction (text PDFs only)
- [x] `Provider` interface: OpenAI-compatible (Ollama default), hosted implementation, fake provider for tests
- [x] Extraction prompt v1 with structured output, Pydantic validation, one retry with the validation error, normalization (dates, amounts)
- [x] Token, cost, latency logged per call
- [x] Batch runner over the dataset writes predictions
- [x] Runs with 2 local Qwen sizes on dataset v1 (the hosted model run moved to M8, see below)
- [x] Error analysis: the 10 worst documents per model, grouped by cause
- [x] **Quality report v1** committed in `evals/reports/`

Done when: report v1 is committed with real numbers for both local models side by side, including cost and latency.

Scope change: the hosted model run moved from M2 to M8. Hosted runs cost money and there is no hosted API budget at this point. The hosted provider is built and tested in M2, so the later run needs no code changes. Until then, report v1 and the README name only the local models.

## M3. API, storage, queue, worker, Postman

- [x] Users and tenants tables; `invoiceflow create-user` CLI prints an API key; Bearer auth on the API; roles `admin` and `viewer`
- [x] Storage adapter (S3 API; MinIO locally), random keys, presigned download URLs
- [x] `POST /documents` (multipart): size, page and type guards; idempotency by file hash per tenant; S3 object, then document row + job in one DB transaction; orphan objects cleaned up
- [x] `GET /documents` (filters, pagination), `GET /documents/{id}` (fields, checks, status), `GET /documents/{id}/file`, export as JSON and CSV
- [x] Worker with `FOR UPDATE SKIP LOCKED`, visibility timeout, retries with backoff, dead-letter status after N attempts, graceful shutdown
- [x] Tenant-scoped repository layer and isolation tests (list, by ID, download)
- [x] `postman/InvoiceFlow.postman_collection.json` + `postman/local.postman_environment.json` (base URL, API key variable), with test scripts on key requests; runnable in CI with Newman against Compose
- [x] ADR 0001: Postgres queue instead of Kafka

Done when: the full upload, process, inspect flow works from Postman against `docker compose up` with local Qwen, and integration tests prove no double processing, retry then DLQ, idempotent re-upload, and tenant isolation.

## M4. Business checks

- [x] Arithmetic checks with rounding tolerance
- [x] PO match: supplier, totals, line quantities and prices within configurable tolerance
- [x] Duplicate detection (supplier + invoice number, plus near-duplicate on amount and date)
- [x] Required fields and date sanity
- [x] Each check returns a typed result with a human-readable reason, exposed in the API and Postman
- [x] Check precision and recall on injected problems added to the eval report

Done when: checks are unit tested and their recall on injected problems is in a committed report.

## M5. Review and audit, API first

- [x] Routing rules from `CLAUDE.md`; every review item lists its reasons
- [x] API: review queue, correct fields, approve, reject (admin only); Postman requests added
- [x] Corrections stored; audit log of every state change with actor and timestamp, exposed in the detail endpoint
- [x] Routing metrics in the report: auto-approved share, share of wrong extractions caught

Done when: review works end to end from Postman and routing metrics are reported.

Scope note: the routing rule "low agreement across a cheap re-check" from `CLAUDE.md` is not built in M5. It needs a second LLM call per document and its own measurement; it is one of the options for the measured improvement attempt in M8.

## M6. Web app

- [x] Session login for users from the CLI; CSRF; login rate limit
- [x] "View demo" button: read-only `viewer` session on the seeded demo tenant
- [x] `invoiceflow seed-demo --reset`: loads sample invoices from the synthetic generator and processes them
- [x] Pages: login, upload (admin, drag and drop, several files), document list (status, supplier, total, filters, live status via HTMX polling), document detail (PDF preview next to fields, checks, review reasons, audit trail), review actions (admin), export
- [x] Jinja2 + HTMX + Tailwind (standalone CLI); responsive; light and dark theme with a switch; empty and error states designed
- [x] ADR 0002: server-rendered UI instead of an SPA

Done when: a visitor goes from landing page to a sample invoice's extracted data and checks in under a minute, and an admin can upload and review in the browser.

## M7. Demo hardening and deploy readiness

- [x] Global daily LLM spend cap with a clear "demo paused" message; hard limit also set on the hosted provider account (a manual step for whoever deploys; `docs/deploy.md` says how)
- [x] Optional visitor upload behind `DEMO_UPLOADS_ENABLED` (sandbox tenant, small per-session and per-IP limits, 24 h retention, banner); each guard tested
- [x] `docker-compose.prod.yml` with Caddy (TLS), one image for api and worker, migrations as a one-off command
- [x] `docs/deploy.md`: run on any VPS with Docker; env var reference; S3 and LLM provider swap by env only
- [x] Deploy to whatever target is chosen at that point (if none yet, done criteria still hold locally with the prod compose file). No target is chosen yet: verified locally from a clean clone with only `.env.prod` filled in
- [x] First run without extra commands: `docker compose up` seeds the demo tenant when it is empty
- [x] `invoiceflow create-admin`: one command that creates an admin with a password for the web sign-in
- [x] `docs/try-it.md`, linked from the README: look around with no LLM; upload your own PDFs with Ollama + Qwen; use a hosted model with the spend cap

Done when: the prod compose file runs from a clean machine with only env vars changed, the spend cap stops processing in a test, and a fresh clone shows the seeded demo after `docker compose up` with no other command.

Scope change: the last three items were added to M7. No deploy target is chosen, so the main way to see the project is to download it and run it locally; that path must work with one command and be written down. They are small and reuse existing code (`seed-demo` already skips a seeded tenant; `create-user` and `set-password` already exist).

## M8. Improve, finish, publish

- [ ] Hosted model run on dataset v1 (moved from M2), reported side by side with the local models
- [ ] One measured improvement attempt (for example prompt v2, a re-check pass, or a small local model with review fallback), kept only if the report shows it helps
- [ ] Optional: OCR path for scanned PDFs, reported separately
- [ ] **Quality report v2** with v1 vs v2 comparison, per model
- [ ] README final: demo link (if deployed), GIF, metrics table per model, architecture diagram, quick start with Ollama, Postman section, ADR links, limitations, "What production would add" (SSO, password reset, per-tenant encryption, ERP connectors, backups)

Done when: a stranger can run it locally with Ollama or open the demo, and find every README number in a report.

## Scope priority

If scope must shrink, cut in this order: OCR, visitor upload, Newman in CI, CSV export.

## Possible later work

Not planned in any milestone; written down so the idea is not lost, not as a promise.

- **Invite links.** An admin "Users" page that creates a user and shows a one-time link (stored hashed, expires, works once) where the person sets a password. No email sending. It only matters on a hosted instance, to give a specific person a real account; until then `invoiceflow create-admin` and `create-user` cover it. Public sign-up stays out of scope.
- **Contract extraction**, as a second document type.
