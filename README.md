# InvoiceFlow AI

> **About this repository.** I built an invoice-processing service for a small company (client under NDA). This repo is a separate public rebuild of that kind of system, written from scratch: it shares no code or data with the client's deployment. It runs on synthetic demo invoices and local Qwen models via Ollama, and every quality number below is measured on the synthetic set, not on client data.

A service that extracts structured data from supplier invoice PDFs with an LLM, checks it against purchase orders and business rules, and sends only uncertain or failing invoices to a human reviewer, with field-level accuracy measured against ground truth.

> **Status: reference implementation, in progress.** A demo system with synthetic data; this repository itself is not used in production. Built so far: extraction with local LLMs and a measured quality report, and a JSON API around it: API keys, PDF upload to S3-compatible storage, a Postgres job queue with a worker, document list, detail, download and export, with a Postman collection, business checks on every extracted invoice, review routing with a human review API and an audit log, and a server-rendered web app on the same service layer: sign-in, a read-only demo, upload, the document list and detail with the PDF, and review in the browser. For hosting: a daily LLM spend cap, optional visitor sandboxes that delete themselves, and a production compose file with HTTPS (Caddy), checked in CI. The roadmap is in [docs/PLAN.md](docs/PLAN.md).

**Try it on your machine:** [docs/try-it.md](docs/try-it.md) takes you from `docker compose up` to the demo, then to your own uploads with a local or hosted model. To host it: [docs/deploy.md](docs/deploy.md).

![An invoice in review: the PDF next to the fields the model read, with the failed check that sent it to a person](docs/images/document-detail.png)

## What it does

Built:

- Extracts supplier, tax ID, invoice number, dates, currency, PO number, totals and line items from text-based invoice PDFs, with a JSON schema request, Pydantic validation and one retry that shows the model its errors.
- Measures every extraction field by field against a synthetic dataset with known answers, and lists what each model got wrong.
- JSON API with per-user API keys and tenant isolation: upload a PDF (size, page and type guards; the same file twice returns the same document), list and filter documents, see the extracted fields, get a short-lived download link, export as JSON or CSV.
- Background processing: a Postgres queue (`SKIP LOCKED`) and a worker with retries, backoff, a dead-letter state and a fencing token ([ADR 0001](docs/adr/0001-postgres-queue.md)).
- Business checks on every extracted invoice, each with reasons a person can read: required fields, arithmetic (and amounts with too many decimals), date sanity, a match against the purchase order and the supplier's tax ID in the vendor master, and duplicates (the same invoice number, or the same total within days). Suppliers and purchase orders are imported per tenant with `invoiceflow import-master-data`.
- Review routing: each invoice is auto-approved, or sent to human review with the reasons listed (an invalid model answer, a failed check, or a supplier with no approved invoice yet). A reviewer corrects fields, which re-runs the checks, then approves or rejects. Every status change is written to an append-only audit log with who, when and why.
- Web app ([ADR 0002](docs/adr/0002-server-rendered-ui.md)): server-rendered pages with Jinja2 and HTMX, no JavaScript framework. Visitors open a read-only demo with one click. Admins upload several PDFs at once, follow each status live, see the PDF next to the extracted fields, the checks and the audit trail, correct fields, approve and reject. Lists export to CSV or JSON. Light and dark theme, phone layouts, and a strict Content Security Policy.

Planned:

- Re-check uncertain invoices with a second LLM pass and route on disagreement.
- Compare a hosted model with the local ones on the same dataset.

## Measured accuracy

From the [latest quality report](evals/reports/2026-12-20-v1-qwen3.5-4b-vs-qwen3.5-9b.md): synthetic dataset v1 (150 invoices, 4 layouts, 1,086 line items), prompt v1, local models through Ollama on one laptop (RTX 3060 Laptop GPU 6 GB, i5-12500H, 31 GB RAM). Brackets show the Wilson 95% interval.

| Metric | qwen3.5:4b | qwen3.5:9b |
|---|---:|---:|
| Invoices with every field and line item correct | 84.7% (78.0-89.6) | 90.7% (84.9-94.4) |
| Line items F1 | 1.000 | 1.000 |
| Supplier tax ID correct | 86.0% (79.5-90.7) | 90.7% (84.9-94.4) |
| Failed extractions | 0 | 0 |
| Latency per invoice, p50 / p95 | 6.4 s / 25.2 s | 22.8 s / 94.0 s |
| Cost per invoice | $0 (local) | $0 (local) |

Almost all errors are the supplier tax ID on one layout, where the buyer's VAT number is printed at the top and the supplier's only in the footer. The report counts every error and shows the worst invoices side by side with the truth. Synthetic invoices are easier than real ones, so treat these numbers as an upper bound.

**Business checks**, from the same report. The dataset has 30 invoices with one injected problem each: 8 wrong totals, 8 PO mismatches, 7 duplicates, 7 missing fields. The checks run on each model's extracted fields, and on the printed values (ground truth) to measure the rules alone.

| Metric | ground truth | qwen3.5:4b | qwen3.5:9b |
|---|---:|---:|---:|
| Injected problems found | 30 of 30 | 30 of 30 | 30 of 30 |
| Other flags | 0 | 22 | 14 |
| Invoices read wrong that fail a check | n/a | 23 of 23 | 14 of 14 |

Every other flag is on an invoice the model read wrong (mostly the supplier tax ID), so a person would see it in review. With 7-8 problems per kind the intervals are wide: 7 of 7 found has a Wilson 95% lower bound of 64.6%. Two of the rules (the tax ID in the vendor master, and too many decimals) were added after a first run showed these misreads passing; the report says so.

**Review routing**, from the same report. Documents are routed in dataset order; a supplier counts as seen after its first invoice.

| Metric | ground truth | qwen3.5:4b | qwen3.5:9b |
|---|---:|---:|---:|
| Auto-approved | 75.3% (113 of 150) | 62.7% (94 of 150) | 68.0% (102 of 150) |
| Wrong extractions sent to review | n/a | 23 of 23 (85.7-100) | 14 of 14 (78.5-100) |
| Auto-approved but wrong | 0 | 0 of 94 | 0 of 102 |
| Injected problems auto-approved | 0 of 30 | 0 of 30 | 0 of 30 |

On the printed values, 37 invoices go to review: the 30 with a problem and the first invoice of each of the 12 suppliers (5 are both). Each model's misreads add more: 19 for qwen3.5:4b, 11 for qwen3.5:9b. Every wrong extraction here happened to break a rule; a misread that still adds up and matches the PO (for example a due date off by a day) would be auto-approved.

## Quick start

Requirements: Docker with Compose, and [Ollama](https://ollama.com) on the host with a Qwen model to process your own uploads. The seeded demo needs no LLM.

```bash
ollama pull qwen3.5:9b          # or set LLM_MODEL in .env to a model you have
cp .env.example .env
docker compose up -d
curl http://localhost:8000/ready
```

This starts the API, the worker, Postgres and MinIO, and on the first start loads the demo (see [Web app](#web-app)). `/ready` returns `200` with `"status": "ok"` when the database, storage and LLM endpoint are all reachable, and `503` with the reason for each failing check otherwise.

| Service | URL |
|---|---|
| Web app | http://localhost:8000 |
| API docs (Swagger) | http://localhost:8000/docs |
| Storage console (MinIO) | http://localhost:9001 (login: `S3_ACCESS_KEY` / `S3_SECRET_KEY` from `.env`) |
| Database UI (Adminer) | http://localhost:8080 (system PostgreSQL, server `db`, user/password/database from `.env`) |

All ports bind to `127.0.0.1` only. Data lives in Docker volumes and survives restarts; `docker compose down -v` deletes it.

A step-by-step guide, with sample invoices to upload and what to expect from each, is in [docs/try-it.md](docs/try-it.md). For a server with HTTPS (Caddy), the production compose file and every setting, see [docs/deploy.md](docs/deploy.md).

### Ollama on Linux

Containers reach Ollama on the host through `host.docker.internal`. On Linux, Ollama listens on `127.0.0.1` by default, which containers cannot reach. Make it listen on all interfaces:

```bash
sudo systemctl edit ollama
# add:
# [Service]
# Environment="OLLAMA_HOST=0.0.0.0:11434"
# Environment="OLLAMA_CONTEXT_LENGTH=8192"
sudo systemctl restart ollama
```

`OLLAMA_CONTEXT_LENGTH` matters for extraction: Ollama's default context of 4096 tokens is shared by input and output, and cuts off the answers for the longest invoices.

Ollama's API has no authentication, so this also exposes it to your local network. Keep a firewall that blocks incoming connections and allows only Docker networks, for example with `ufw`:

```bash
sudo ufw default deny incoming
sudo ufw allow from 172.16.0.0/12 to any port 11434 proto tcp
sudo ufw enable
```

## Web app

Open http://localhost:8000 and click **View demo**. `docker compose up` runs `invoiceflow seed-demo` once as a one-off service; it loads the 150 synthetic invoices of dataset v1 into a tenant named `demo`, with the answers qwen3.5:9b gave in the recorded eval run (`evals/runs/v1-qwen3.5-9b.jsonl`), so it needs no LLM and takes seconds. The checks run as they would in the worker, on the report's reference date. The seed approves the first invoice of each supplier when nothing else is wrong with it, as a reviewer would; with the other invoices routed from there, the demo shows 95 auto-approved, 12 approved and 43 in review. "View demo" signs the visitor in as a read-only viewer of that tenant.

`seed-demo` leaves a `demo` tenant that already has documents alone, so restarts change nothing. `docker compose exec api invoiceflow seed-demo --reset` **deletes every document in the `demo` tenant**, with its files, and loads the demo again. Keep your own uploads in another tenant.

To upload and review in the browser, create an admin (it asks for a password of at least 12 characters, twice) and sign in at http://localhost:8000/login:

```bash
docker compose exec -it api invoiceflow create-admin --email you@example.com
```

The admin goes into a tenant named `workspace` (`--tenant` picks another), not into `demo`: "View demo" visitors see every document in the demo tenant. It also prints an API key for Postman. For an existing user, `invoiceflow set-password --email ...` sets or changes the password.

![The review panel: why the invoice needs a person, the fields to correct, approve or reject](docs/images/review-panel.png)

![The review queue in the dark theme](docs/images/review-queue-dark.png)

Sessions are server-side, in Postgres, with an `HttpOnly`, `SameSite=Lax` cookie; every form carries a CSRF token, and failed sign-ins are limited per email and per IP address. The settings, in `.env`:

| Variable | Default | What it does |
|---|---|---|
| `SESSION_COOKIE_SECURE` | `true` (`false` in `.env.example`) | Send the session cookie over HTTPS only. Keep `true` anywhere but `localhost`. |
| `SESSION_MAX_AGE_HOURS` | `12` | How long a sign-in lasts. |
| `LOGIN_MAX_FAILURES_PER_EMAIL` | `5` | Failed sign-ins allowed per email in the window. |
| `LOGIN_MAX_FAILURES_PER_IP` | `20` | Failed sign-ins allowed per IP address in the window. |
| `LOGIN_WINDOW_MINUTES` | `15` | The window for both limits. |
| `DEMO_DATASET_DIR`, `DEMO_RUN_FILE` | dataset v1, the qwen3.5:9b run | What `seed-demo` loads. The Docker image ships both. |

## API and Postman

The API uses Bearer API keys. There is no sign-up: create users from the command line. Each command prints a key once.

```bash
docker compose exec api invoiceflow create-user --email admin@example.com --role admin --tenant acme
docker compose exec api invoiceflow create-user --email viewer@example.com --role viewer --tenant acme
docker compose exec api invoiceflow create-user --email other@example.com --role admin --tenant other
```

`admin` can upload and review; `viewer` can only read. A document of another tenant is always `404`.

The PO and supplier checks need the tenant's suppliers and purchase orders. Import the dataset's (run again after a change; it updates in place):

```bash
docker compose cp evals/dataset/v1/suppliers.json api:/tmp/suppliers.json
docker compose cp evals/dataset/v1/purchase_orders.json api:/tmp/purchase_orders.json
docker compose exec api invoiceflow import-master-data --tenant acme \
  --suppliers /tmp/suppliers.json --purchase-orders /tmp/purchase_orders.json
```

| Endpoint | What it does |
|---|---|
| `POST /documents` | Upload a PDF (multipart field `file`). `201` new, `200` for a file this tenant already uploaded. |
| `GET /documents` | List, newest first. Filters `status`, `created_from`, `created_to`; `limit` and `cursor` for pages. |
| `GET /documents/{id}` | The document, its job, the latest extraction (fields, model, prompt, tokens, cost, latency, check results with reasons), the routing reasons and the audit trail. |
| `GET /documents/{id}/file` | A short-lived download link. |
| `GET /documents/export?format=json\|csv` | Export with the same filters as the list, with the names of the failed checks. |
| `GET /review` | The review queue: documents in `needs_review`, oldest first, with their reasons. |
| `POST /documents/{id}/corrections` | Correct fields (send only the ones to change). Stores a new extraction, keeps the model's, and re-runs the checks. |
| `POST /documents/{id}/approve` | Approve, with an optional `comment`. Allowed while checks fail; the audit log records which. |
| `POST /documents/{id}/reject` | Reject, with a required `reason`. |
| `GET /me` | The user and tenant behind a key. |

The full reference is at http://localhost:8000/docs.

A document's status moves `queued` -> `processing` -> `auto_approved` or `needs_review` -> `approved` or `rejected`. After the last retry, a job that keeps failing leaves the document `failed`. Review actions are for admins and only on `needs_review` documents; anything else is `409` with the current status.

**Postman.** Import `postman/InvoiceFlow.postman_collection.json` and `postman/local.postman_environment.json`. In the environment, set `adminKey`, `viewerKey` (same tenant) and `otherTenantKey` (another tenant) to the keys from above. The upload requests send synthetic invoices from `evals/dataset/v1/documents/`: set Postman's Settings > General > Working directory to this repository, or pick a file in the request's Body tab. Run the collection with the Collection Runner:

- Folders 1-4 check auth, upload, read, export and tenant isolation. Folder 5 checks the review rules: a viewer cannot approve, a rejection needs a reason, and a document that is not in review cannot be approved. They need no worker.
- Folder 6 waits until the worker has extracted the invoice (it checks every 5 seconds, for up to 10 minutes), then checks the fields and that the business checks ran.
- Folder 7 uploads an invoice whose total is 10.00 more than subtotal + tax, and checks that `arithmetic` fails with the reason. It needs the master data imported as above.
- Folder 8 reviews that invoice: it is in the queue with the reason, the total is corrected, the check passes, it is approved, and the audit trail shows each step. Run again against the same stack, folder 8 is skipped: the invoice is already approved.

**Newman.** The same collection runs from the command line. The script creates fresh users, imports the dataset's suppliers and purchase orders, and needs Node.js:

```bash
postman/run-newman.sh                     # folders 1-5
postman/run-newman.sh --with-processing   # also folders 6-8: need the worker and Ollama
```

CI runs folders 1-5 against Docker Compose on every push, without a worker or an LLM.

## Development

Requirements: Python 3.12 and [uv](https://docs.astral.sh/uv/).

```bash
uv sync
uv run ruff check . && uv run ruff format --check .
uv run mypy                  # checks src and evals
uv run pytest            # integration tests start a throwaway Postgres in Docker
scripts/build-css.sh --check   # the committed CSS matches the templates
```

The web app's CSS is built with the Tailwind standalone CLI, pinned by version and checksum; there is no Node toolchain. After changing a template's classes, run `scripts/build-css.sh` and commit `src/invoiceflow/web/static/app.css`.

To run the API on the host (for example under a debugger) while the other services run in Docker:

```bash
docker compose up -d db minio migrate storage-init
uv run uvicorn invoiceflow.api.app:create_app --factory --reload
```

`.env` values point at `localhost`, so the same file works for both setups.

Migrations run as a separate command: `uv run alembic upgrade head` (Compose runs it in the `migrate` service).

## Evals

The dataset is synthetic and versioned; its files are checked against a manifest. Runs and reports are committed, so every number can be recomputed without calling a model.

```bash
uv run python -m evals.dataset.build --version v1 --verify      # dataset files match the manifest
uv run python -m evals.extract --dataset v1 --model qwen3.5:4b --out evals/runs/v1-qwen3.5-4b.jsonl
uv run python -m evals.run --dataset v1 --predictions evals/runs/*.jsonl --routing   # writes evals/reports/
uv run python -m evals.analyze --dataset v1 --predictions evals/runs/v1-qwen3.5-4b.jsonl
```

`evals.extract` resumes a stopped run, records the model settings, code commit and hardware next to the predictions, and refuses to write into `evals/runs/` from uncommitted code. Use `--limit 10` for a smoke run and `--env-file` for another LLM endpoint. `--checks` runs the business checks on the extracted fields, in document order, with the dataset's suppliers and purchase orders and a fixed reference date. `--routing` adds the routing rules on top of the checks (it implies `--checks`) and scores how many wrong extractions reach review. No eval calls an LLM to score; scoring is plain code.

## Stack

Python 3.12, FastAPI, SQLAlchemy 2 (async) + Alembic, Postgres 16, S3 API (MinIO locally), Pydantic v2, Jinja2 + HTMX + Tailwind CSS (standalone CLI), uv, pytest, Docker Compose, GitHub Actions.

## License

[MIT](LICENSE)
