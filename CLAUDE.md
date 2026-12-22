# InvoiceFlow AI

Public reference implementation: a from-scratch rebuild of an invoice-processing service, separate from any client deployment and sharing no code or data with it. Shared rules (honest wording, confidentiality, evals, quality bar) are in `../CLAUDE.md` and apply here. The milestone plan is in `docs/PLAN.md`; work through it in order.

## What it is

A service that takes supplier invoices (PDF), extracts structured data with an LLM, checks it against purchase orders and business rules, and sends uncertain or failing documents to a human reviewer. Every extraction is measured against ground truth at field level.

API first: every feature ships as a JSON API with a Postman collection before any UI exists. The web app comes later on top of the same API: an admin uploads and reviews invoices; demo visitors browse a pre-seeded tenant (and, if `DEMO_UPLOADS_ENABLED`, upload a few files of their own). A hosted demo is part of the deliverable, but the hosting target is not chosen, so nothing may depend on a specific vendor.

The client story it must tell: "An accounts payable team gets hundreds of invoices a month. This extracts them, catches mismatches with POs and duplicates, and only shows a human the ones that need a human, with numbers on how accurate it is."

## Scope

In scope:
- Invoice PDFs (text-based first, scanned via OCR as a later milestone).
- Fields: supplier name, supplier VAT/tax ID, invoice number, invoice date, due date, currency, PO number, subtotal, tax, total, line items (description, quantity, unit price, amount).
- Checks: arithmetic (lines sum to subtotal, subtotal + tax = total), PO match (supplier, amounts, quantities within tolerance), duplicate invoice detection, required fields present, date sanity.
- Human review queue with corrections stored, and an audit log of every state change.
- Field-level evals and a quality report.
- JSON API (upload, status, list, detail, export, review) with a Postman collection and environment in `postman/`.
- Web app: sign in, upload, document list with status and filters, document detail (PDF next to extracted fields, check results, review reasons), review, CSV/JSON export.
- Minimal auth and tenant isolation; original files in S3-compatible storage.
- Demo: seeded sample invoices, read-only visitor access, optional limited visitor upload behind a flag, LLM spend cap.

Out of scope unless a milestone says otherwise: contracts, ERP integrations, public sign-up, SSO/OAuth, password reset by email, billing, email ingestion, Kubernetes. Contract extraction is a possible stretch after the plan is done.

## Architecture

```
JSON API (Bearer API keys; Postman)  +  web app later (session cookies), same service layer
upload -> guards (size, pages, type, quota) -> S3 object, then documents row + job (one DB tx)
jobs (Postgres queue, SKIP LOCKED) -> worker
worker: parse PDF -> LLM extract (Pydantic schema) -> validate -> checks -> route
route: auto_approved | needs_review (reasons listed) | failed (DLQ after N retries)
review -> corrections -> audit_log ; evals read ground truth + corrections
```

- **Stack:** Python 3.12, FastAPI, Postgres 16, SQLAlchemy 2 + Alembic, Pydantic v2, `uv`, pytest, Docker Compose. Web UI: server-rendered Jinja2 + HTMX, styled with Tailwind via the standalone CLI (no Node toolchain). No SPA: it keeps one language and one deploy, and the pages are forms and tables. It must look polished; it is what a client sees first.
- **Auth (minimal):** no public sign-up. Users are created with a CLI command (`invoiceflow create-user --role admin`). API: per-user API keys (stored hashed) sent as Bearer tokens, which is what Postman uses. Web: email + password (argon2), server-side sessions in Postgres, HttpOnly + SameSite cookies, CSRF on forms, login rate limit. Roles: `admin` (upload, review, manage demo data) and `viewer` (read only). Demo visitors get a one-click `viewer` session on the shared demo tenant; no OAuth, no email sending.
- **Tenant isolation:** every tenant-owned table has `tenant_id`; all queries go through a repository layer that requires it. Integration tests prove user A cannot read, download, or review user B's documents (by list, by ID, by storage key).
- **Storage:** original PDFs in S3-compatible storage (MinIO in Docker Compose, any S3 in the hosted demo). Keys are random, not file names. Downloads via short-lived presigned URLs after a tenant check.
- **Demo guards:** always: max file size (e.g. 5 MB) and page count (e.g. 10), PDF checked by magic bytes, global daily LLM spend cap that pauses processing with a clear message. Only when `DEMO_UPLOADS_ENABLED=true`: visitor uploads go to a short-lived sandbox tenant, a few files per session and per IP per day, deleted after 24 h, with a banner saying not to upload real or personal invoices. Seeded demo data is restored by a command (`invoiceflow seed-demo --reset`). Limits come from config.
- **Deploy-agnostic (12-factor):** all config from env vars (DB URL, S3 endpoint/bucket/keys, LLM base URL/model/key, limits); no vendor SDKs beyond the S3 API and the LLM providers; same image for API and worker; `docker-compose.yml` for dev and `docker-compose.prod.yml` (with Caddy for TLS) that runs on any VPS. Logs to stdout, health and readiness endpoints, migrations as a separate one-off command.
- **Queue:** Postgres `SELECT ... FOR UPDATE SKIP LOCKED`, not Kafka. Record why in `docs/adr/0001-postgres-queue.md` (volume of hundreds-to-thousands of docs/day, one fewer service, transactional enqueue with the document row). Retries with exponential backoff, max attempts, then dead-letter status. Idempotency key per upload (file hash).
- **LLM layer:** `Provider` interface with an OpenAI-compatible implementation that serves both local servers and the hosted OpenAI API. A fake provider with recorded responses for tests. Prompts in `src/invoiceflow/prompts/` with a version id stored on every extraction.
- **Local dev default: Ollama + Qwen**, via the OpenAI-compatible provider: `LLM_PROVIDER=openai_compatible`, `LLM_BASE_URL=http://host.docker.internal:11434/v1` (on Linux add `extra_hosts: ["host.docker.internal:host-gateway"]` to the app and worker services), `LLM_MODEL` = the Qwen tag pulled locally. Small local models break JSON more often: use JSON-schema / format mode where the server supports it, validate with Pydantic, retry once with the validation error, then mark the document for review. Never assume a hosted API key exists in dev.
- **Confidence:** do not trust the model's self-reported confidence alone. Route to review on: failed validation, failed check, missing required field, low agreement across a cheap re-check, or a supplier seen for the first time. Each review item lists its reasons.

## Repo layout (target)

```
src/invoiceflow/   api/  web/ (templates, static)  auth/  storage/  worker/  extraction/  checks/  review/  guards/  db/  llm/
src/invoiceflow/prompts/   versioned prompt files (shipped inside the package)
evals/             dataset/ (generator + ground truth)  run.py  reports/
tests/             unit/  integration/
docs/              PLAN.md  adr/  architecture.md
```

## Data

No real invoices from any company, ever. The dataset is synthetic, generated by `evals/dataset/generate.py` from templates with known ground truth: several layouts, currencies, line-item counts, and injected problems (wrong total, PO mismatch, duplicate, missing field). Dataset has a version; reports name it. A public invoice dataset may be added later only if its license allows it, and is reported separately.

## Metrics (in every quality report)

- Per field: exact match and normalized match (dates, amounts, IDs normalized).
- Line items: precision / recall / F1 on matched rows.
- Document level: share of documents with all fields correct.
- Checks: precision / recall on injected problems.
- Routing: share auto-approved; share of wrong extractions that were caught by review routing (this is the number a client cares about most).
- Cost per document, latency p50 / p95.
- Every metric broken down per model: at least one local model (Qwen via Ollama, cost reported as 0 with hardware noted) and one hosted model, side by side.
- Small-sample results get confidence intervals (Wilson).

## Commands (keep these working)

```
uv run ruff check . && uv run ruff format --check .
uv run mypy                  # src and evals (paths in pyproject.toml)
uv run pytest
docker compose up            # api + worker + Postgres + MinIO; LLM = Ollama on host
docker compose -f docker-compose.prod.yml --env-file .env.prod up -d --build   # see docs/deploy.md
uv run invoiceflow create-admin --email ...               # web sign-in + an API key for Postman
uv run invoiceflow create-user --email ... --role admin   # prints an API key for Postman
uv run invoiceflow seed-demo --reset
uv run python -m evals.dataset.build --version v1 --verify   # dataset files match manifest
uv run python -m evals.run --dataset v1 --predictions <file.jsonl>   # writes evals/reports/
```

## Do not

- Claim accuracy numbers that are not in a committed report.
- Call the project production-ready. It is a public reference implementation; the README has a "What production would add" section.
- Call a real LLM in unit tests or in default CI.
- Add Kafka, Celery, Redis, LangChain, a vector DB, or a JS framework without an ADR that justifies it.
- Write a query on tenant data that does not filter by `tenant_id`.
- Store uploads on local disk or under user-supplied file names.
- Hardcode hostnames, cloud vendors, or file paths; everything deploy-specific comes from env.
- Build a UI page for a feature whose API and Postman requests are not done yet.


## Planning workflow
- docs/PLAN.md is the roadmap and the only source of truth for scope and milestones.
- docs/plans/ holds one task-level plan per milestone, written before coding that milestone.
- Never change scope in docs/plans/; if scope must change, update docs/PLAN.md and say why.
- When a milestone is done, tick its boxes in docs/PLAN.md.
