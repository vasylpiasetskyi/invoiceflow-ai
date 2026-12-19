# InvoiceFlow AI

A service that extracts structured data from supplier invoice PDFs with an LLM, checks it against purchase orders and business rules, and sends only uncertain or failing invoices to a human reviewer, with field-level accuracy measured against ground truth.

> **Status: reference implementation, in progress.** A demo system with synthetic data, not used in production. Built so far: extraction with local LLMs and a measured quality report, and a JSON API around it: API keys, PDF upload to S3-compatible storage, a Postgres job queue with a worker, document list, detail, download and export, with a Postman collection, and business checks on every extracted invoice. Review routing and the web app are not built yet. The roadmap is in [docs/PLAN.md](docs/PLAN.md).

## What it does

Built:

- Extracts supplier, tax ID, invoice number, dates, currency, PO number, totals and line items from text-based invoice PDFs, with a JSON schema request, Pydantic validation and one retry that shows the model its errors.
- Measures every extraction field by field against a synthetic dataset with known answers, and lists what each model got wrong.
- JSON API with per-user API keys and tenant isolation: upload a PDF (size, page and type guards; the same file twice returns the same document), list and filter documents, see the extracted fields, get a short-lived download link, export as JSON or CSV.
- Background processing: a Postgres queue (`SKIP LOCKED`) and a worker with retries, backoff, a dead-letter state and a fencing token ([ADR 0001](docs/adr/0001-postgres-queue.md)).
- Business checks on every extracted invoice, each with reasons a person can read: required fields, arithmetic (and amounts with too many decimals), date sanity, a match against the purchase order and the supplier's tax ID in the vendor master, and duplicates (the same invoice number, or the same total within days). Suppliers and purchase orders are imported per tenant with `invoiceflow import-master-data`.

Planned:

- Route each invoice: auto-approve, or send to human review with the reasons listed.
- Compare a hosted model with the local ones on the same dataset.

## Measured accuracy

From the [latest quality report](evals/reports/2026-12-19-v1-qwen3.5-4b-vs-qwen3.5-9b.md): synthetic dataset v1 (150 invoices, 4 layouts, 1,086 line items), prompt v1, local models through Ollama on one laptop (RTX 3060 Laptop GPU 6 GB, i5-12500H, 31 GB RAM). Brackets show the Wilson 95% interval.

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

## Quick start

Requirements: Docker with Compose, and [Ollama](https://ollama.com) on the host with a Qwen model.

```bash
ollama pull qwen3.5:9b          # or set LLM_MODEL in .env to a model you have
cp .env.example .env
docker compose up -d
curl http://localhost:8000/ready
```

This starts the API, the worker, Postgres and MinIO. `/ready` returns `200` with `"status": "ok"` when the database, storage and LLM endpoint are all reachable, and `503` with the reason for each failing check otherwise.

| Service | URL |
|---|---|
| API docs (Swagger) | http://localhost:8000/docs |
| Storage console (MinIO) | http://localhost:9001 (login: `S3_ACCESS_KEY` / `S3_SECRET_KEY` from `.env`) |
| Database UI (Adminer) | http://localhost:8080 (system PostgreSQL, server `db`, user/password/database from `.env`) |

All ports bind to `127.0.0.1` only. Data lives in Docker volumes and survives restarts; `docker compose down -v` deletes it.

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

## API and Postman

The API uses Bearer API keys. There is no sign-up: create users from the command line. Each command prints a key once.

```bash
docker compose exec api invoiceflow create-user --email admin@example.com --role admin --tenant demo
docker compose exec api invoiceflow create-user --email viewer@example.com --role viewer --tenant demo
docker compose exec api invoiceflow create-user --email other@example.com --role admin --tenant other
```

`admin` can upload; `viewer` can only read. A document of another tenant is always `404`.

The PO and supplier checks need the tenant's suppliers and purchase orders. Import the dataset's (run again after a change; it updates in place):

```bash
docker compose cp evals/dataset/v1/suppliers.json api:/tmp/suppliers.json
docker compose cp evals/dataset/v1/purchase_orders.json api:/tmp/purchase_orders.json
docker compose exec api invoiceflow import-master-data --tenant demo \
  --suppliers /tmp/suppliers.json --purchase-orders /tmp/purchase_orders.json
```

| Endpoint | What it does |
|---|---|
| `POST /documents` | Upload a PDF (multipart field `file`). `201` new, `200` for a file this tenant already uploaded. |
| `GET /documents` | List, newest first. Filters `status`, `created_from`, `created_to`; `limit` and `cursor` for pages. |
| `GET /documents/{id}` | The document, its job and the latest extraction (fields, model, prompt, tokens, cost, latency, check results with reasons). |
| `GET /documents/{id}/file` | A short-lived download link. |
| `GET /documents/export?format=json\|csv` | Export with the same filters as the list, with the names of the failed checks. |
| `GET /me` | The user and tenant behind a key. |

The full reference is at http://localhost:8000/docs.

**Postman.** Import `postman/InvoiceFlow.postman_collection.json` and `postman/local.postman_environment.json`. In the environment, set `adminKey`, `viewerKey` (same tenant) and `otherTenantKey` (another tenant) to the keys from above. The upload requests send synthetic invoices from `evals/dataset/v1/documents/`: set Postman's Settings > General > Working directory to this repository, or pick a file in the request's Body tab. Run the collection with the Collection Runner:

- Folders 1-4 check auth, upload, read, export and tenant isolation. They need no worker.
- Folder 5 waits until the worker has extracted the invoice (it checks every 5 seconds, for up to 10 minutes), then checks the fields and that the business checks ran.
- Folder 6 uploads an invoice whose total is 10.00 more than subtotal + tax, and checks that `arithmetic` fails with the reason. It needs the master data imported as above.

**Newman.** The same collection runs from the command line. The script creates fresh users, imports the dataset's suppliers and purchase orders, and needs Node.js:

```bash
postman/run-newman.sh                     # folders 1-4
postman/run-newman.sh --with-processing   # also folders 5-6: need the worker and Ollama
```

CI runs folders 1-4 against Docker Compose on every push, without a worker or an LLM.

## Development

Requirements: Python 3.12 and [uv](https://docs.astral.sh/uv/).

```bash
uv sync
uv run ruff check . && uv run ruff format --check .
uv run mypy                  # checks src and evals
uv run pytest            # integration tests start a throwaway Postgres in Docker
```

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
uv run python -m evals.run --dataset v1 --predictions evals/runs/*.jsonl --checks   # writes evals/reports/
uv run python -m evals.analyze --dataset v1 --predictions evals/runs/v1-qwen3.5-4b.jsonl
```

`evals.extract` resumes a stopped run, records the model settings, code commit and hardware next to the predictions, and refuses to write into `evals/runs/` from uncommitted code. Use `--limit 10` for a smoke run and `--env-file` for another LLM endpoint. `--checks` runs the business checks on the extracted fields, in document order, with the dataset's suppliers and purchase orders and a fixed reference date. No eval calls an LLM to score; scoring is plain code.

## Stack

Python 3.12, FastAPI, SQLAlchemy 2 (async) + Alembic, Postgres 16, S3 API (MinIO locally), Pydantic v2, uv, pytest, Docker Compose, GitHub Actions.

## License

[MIT](LICENSE)
