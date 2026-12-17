# InvoiceFlow AI

A service that extracts structured data from supplier invoice PDFs with an LLM, checks it against purchase orders and business rules, and sends only uncertain or failing invoices to a human reviewer, with field-level accuracy measured against ground truth.

> **Status: reference implementation, in progress.** A demo system with synthetic data, not used in production. Built so far: extraction with local LLMs and a measured quality report, on top of the service skeleton (API with health and readiness checks, Postgres, S3-compatible storage, migrations, Docker Compose, CI). Business checks, review, the full API and the web app are not built yet. The roadmap is in [docs/PLAN.md](docs/PLAN.md).

## What it does

Built:

- Extracts supplier, tax ID, invoice number, dates, currency, PO number, totals and line items from text-based invoice PDFs, with a JSON schema request, Pydantic validation and one retry that shows the model its errors.
- Measures every extraction field by field against a synthetic dataset with known answers, and lists what each model got wrong.

Planned:

- Check arithmetic, match against purchase orders, detect duplicates, and validate required fields and dates.
- Route each invoice: auto-approve, or send to human review with the reasons listed.
- Compare a hosted model with the local ones on the same dataset.

## Measured accuracy

From [quality report v1](evals/reports/2026-12-17-v1-qwen3.5-4b-vs-qwen3.5-9b.md): synthetic dataset v1 (150 invoices, 4 layouts, 1,086 line items), prompt v1, local models through Ollama on one laptop (RTX 3060 Laptop GPU 6 GB, i5-12500H, 31 GB RAM). Brackets show the Wilson 95% interval.

| Metric | qwen3.5:4b | qwen3.5:9b |
|---|---:|---:|
| Invoices with every field and line item correct | 84.7% (78.0-89.6) | 90.7% (84.9-94.4) |
| Line items F1 | 1.000 | 1.000 |
| Supplier tax ID correct | 86.0% (79.5-90.7) | 90.7% (84.9-94.4) |
| Failed extractions | 0 | 0 |
| Latency per invoice, p50 / p95 | 6.4 s / 25.2 s | 22.8 s / 94.0 s |
| Cost per invoice | $0 (local) | $0 (local) |

Almost all errors are the supplier tax ID on one layout, where the buyer's VAT number is printed at the top and the supplier's only in the footer. The report counts every error, shows the worst invoices side by side with the truth, and says what the next milestone does about it. Synthetic invoices are easier than real ones, so treat these numbers as an upper bound.

## Quick start

Requirements: Docker with Compose, and [Ollama](https://ollama.com) on the host with a Qwen model.

```bash
ollama pull qwen3.5:9b          # or set LLM_MODEL in .env to a model you have
cp .env.example .env
docker compose up -d
curl http://localhost:8000/ready
```

`/ready` returns `200` with `"status": "ok"` when the database, storage and LLM endpoint are all reachable, and `503` with the reason for each failing check otherwise.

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
uv run python -m evals.run --dataset v1 --predictions evals/runs/*.jsonl    # writes evals/reports/
uv run python -m evals.analyze --dataset v1 --predictions evals/runs/v1-qwen3.5-4b.jsonl
```

`evals.extract` resumes a stopped run, records the model settings, code commit and hardware next to the predictions, and refuses to write into `evals/runs/` from uncommitted code. Use `--limit 10` for a smoke run and `--env-file` for another LLM endpoint. No eval calls an LLM to score; scoring is plain code.

## Stack

Python 3.12, FastAPI, SQLAlchemy 2 (async) + Alembic, Postgres 16, S3 API (MinIO locally), Pydantic v2, uv, pytest, Docker Compose, GitHub Actions.

## License

[MIT](LICENSE)
