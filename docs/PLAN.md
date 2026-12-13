# InvoiceFlow AI: plan

Budget about 110 hours at 8-10 h/week, so about 12 weeks. A milestone is done only when every done criterion holds and CI is green. Check off criteria in this file as they are met.

Order: API first (tested with Postman), UI later. Local LLM by default (Ollama + Qwen), hosted model for comparison. Deploy target not chosen; keep everything env-configured.

Week numbers are targets, not deadlines. If a milestone runs over by more than 50%, stop and cut scope rather than slide the whole plan.

## M0. Skeleton (about 6 h, week 1)

- [ ] `uv` project, `src/invoiceflow` package, ruff, mypy strict, pytest configured
- [ ] Docker Compose: Postgres + MinIO + api; app reaches Ollama on the host (`host.docker.internal`, `host-gateway` on Linux)
- [ ] Settings from env (pydantic-settings), `.env.example` with the local Ollama + Qwen defaults
- [ ] `/health` (process) and `/ready` (DB, storage, LLM endpoint reachable)
- [ ] Alembic with an empty first migration, run as a separate command
- [ ] GitHub Actions: lint, types, tests on push and PR
- [ ] `.gitignore`, MIT license, README stub stating it is a portfolio project in progress
- [ ] `git config user.email` checked to be the personal address

Done when: fresh clone, `docker compose up`, `/ready` returns ok with Ollama running, CI green.

## M1. Dataset and eval harness (about 12 h, weeks 1-2)

- [ ] Ground truth schema (Pydantic) for the fields in `CLAUDE.md`
- [ ] Generator: at least 4 layouts, 2+ currencies, 1-15 line items, renders PDF plus JSON truth
- [ ] Injected problems with labels: wrong total, PO mismatch, duplicate, missing field (about 20% of docs)
- [ ] Dataset v1: about 150 documents, fixed seed, plus a small PO and supplier master table
- [ ] `evals/run.py` computes all metrics in `CLAUDE.md` from a predictions file, grouped by model; tested on hand-made predictions
- [ ] Report template (markdown) with date, git SHA, dataset version, model, prompt version, hardware for local runs

Done when: `evals.run` on a perfect and a deliberately broken predictions file gives the expected numbers.

## M2. Extraction v1 and first quality report (about 16 h, weeks 3-5)

- [ ] PDF text extraction (text PDFs only)
- [ ] `Provider` interface: OpenAI-compatible (Ollama default), hosted implementation, fake provider for tests
- [ ] Extraction prompt v1 with structured output, Pydantic validation, one retry with the validation error, normalization (dates, amounts)
- [ ] Token, cost, latency logged per call
- [ ] Batch runner over the dataset writes predictions
- [ ] Runs with 2 local Qwen sizes and 1 hosted model on dataset v1
- [ ] Error analysis: the 10 worst documents per model, grouped by cause
- [ ] **Quality report v1** committed in `evals/reports/`

Done when: report v1 is committed with real numbers for all three models side by side, including cost and latency. A first Upwork portfolio item can go live here, described as "in progress" with the measured numbers.

## M3. API, storage, queue, worker, Postman (about 19 h, weeks 5-7)

- [ ] Users and tenants tables; `invoiceflow create-user` CLI prints an API key; Bearer auth on the API; roles `admin` and `viewer`
- [ ] Storage adapter (S3 API; MinIO locally), random keys, presigned download URLs
- [ ] `POST /documents` (multipart): size, page and type guards; idempotency by file hash per tenant; S3 object, then document row + job in one DB transaction; orphan objects cleaned up
- [ ] `GET /documents` (filters, pagination), `GET /documents/{id}` (fields, checks, status), `GET /documents/{id}/file`, export as JSON and CSV
- [ ] Worker with `FOR UPDATE SKIP LOCKED`, visibility timeout, retries with backoff, dead-letter status after N attempts, graceful shutdown
- [ ] Tenant-scoped repository layer and isolation tests (list, by ID, download)
- [ ] `postman/InvoiceFlow.postman_collection.json` + `postman/local.postman_environment.json` (base URL, API key variable), with test scripts on key requests; runnable in CI with Newman against Compose
- [ ] ADR 0001: Postgres queue instead of Kafka

Done when: the full upload, process, inspect flow works from Postman against `docker compose up` with local Qwen, and integration tests prove no double processing, retry then DLQ, idempotent re-upload, and tenant isolation.

## M4. Business checks (about 10 h, week 8)

- [ ] Arithmetic checks with rounding tolerance
- [ ] PO match: supplier, totals, line quantities and prices within configurable tolerance
- [ ] Duplicate detection (supplier + invoice number, plus near-duplicate on amount and date)
- [ ] Required fields and date sanity
- [ ] Each check returns a typed result with a human-readable reason, exposed in the API and Postman
- [ ] Check precision and recall on injected problems added to the eval report

Done when: checks are unit tested and their recall on injected problems is in a committed report.

## M5. Review and audit, API first (about 8 h, week 9)

- [ ] Routing rules from `CLAUDE.md`; every review item lists its reasons
- [ ] API: review queue, correct fields, approve, reject (admin only); Postman requests added
- [ ] Corrections stored; audit log of every state change with actor and timestamp, exposed in the detail endpoint
- [ ] Routing metrics in the report: auto-approved share, share of wrong extractions caught

Done when: review works end to end from Postman and routing metrics are reported.

## M6. Web app (about 16 h, weeks 10-11)

- [ ] Session login for users from the CLI; CSRF; login rate limit
- [ ] "View demo" button: read-only `viewer` session on the seeded demo tenant
- [ ] `invoiceflow seed-demo --reset`: loads sample invoices from the synthetic generator and processes them
- [ ] Pages: login, upload (admin, drag and drop, several files), document list (status, supplier, total, filters, live status via HTMX polling), document detail (PDF preview next to fields, checks, review reasons, audit trail), review actions (admin), export
- [ ] Jinja2 + HTMX + Tailwind (standalone CLI); responsive; empty and error states designed
- [ ] ADR 0002: server-rendered UI instead of an SPA

Done when: a visitor goes from landing page to a sample invoice's extracted data and checks in under a minute, and an admin can upload and review in the browser.

## M7. Demo hardening and deploy readiness (about 9 h, week 12)

- [ ] Global daily LLM spend cap with a clear "demo paused" message; hard limit also set on the hosted provider account
- [ ] Optional visitor upload behind `DEMO_UPLOADS_ENABLED` (sandbox tenant, small per-session and per-IP limits, 24 h retention, banner); each guard tested
- [ ] `docker-compose.prod.yml` with Caddy (TLS), one image for api and worker, migrations as a one-off command
- [ ] `docs/deploy.md`: run on any VPS with Docker; env var reference; S3 and LLM provider swap by env only
- [ ] Deploy to whatever target is chosen at that point (if none yet, done criteria still hold locally with the prod compose file)

Done when: the prod compose file runs from a clean machine with only env vars changed, and the spend cap stops processing in a test.

## M8. Improve, finish, publish (about 14 h, weeks 12-13)

- [ ] One measured improvement attempt (for example prompt v2, a re-check pass, or a small local model with review fallback), kept only if the report shows it helps
- [ ] Optional: OCR path for scanned PDFs, reported separately
- [ ] **Quality report v2** with v1 vs v2 comparison, per model
- [ ] README final: demo link (if deployed), GIF, metrics table per model, architecture diagram, quick start with Ollama, Postman section, ADR links, limitations, "What production would add" (SSO, password reset, per-tenant encryption, ERP connectors, backups)
- [ ] Upwork portfolio item: cover image, demo link, 3-4 sentence description with measured numbers only

Done when: a stranger can run it locally with Ollama or open the demo, and find every README number in a report.

## Hour total

M0 6 + M1 12 + M2 16 + M3 19 + M4 10 + M5 8 + M6 16 + M7 9 + M8 14 = 110 h.

If time gets tight, cut in this order: OCR, visitor upload, Newman in CI, CSV export.
