# InvoiceFlow AI

A service that extracts structured data from supplier invoice PDFs with an LLM, checks it against purchase orders and business rules, and sends only uncertain or failing invoices to a human reviewer, with field-level accuracy measured against ground truth.

> **Status: reference implementation, in progress.** A demo system with synthetic data, not used in production. Only the skeleton exists so far: API with health and readiness checks, Postgres, S3-compatible storage, migrations, Docker Compose and CI. Extraction, checks and review are not built yet, and there are no accuracy numbers yet. The roadmap is in [docs/PLAN.md](docs/PLAN.md).

## What it will do

- Extract supplier, invoice number, dates, currency, PO number, totals and line items from invoice PDFs.
- Check arithmetic, match against purchase orders, detect duplicates, and validate required fields and dates.
- Route each invoice: auto-approve, or send to human review with the reasons listed.
- Measure every extraction field by field against a synthetic dataset with known answers, for a local model (Qwen via Ollama) and a hosted model side by side.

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
sudo systemctl restart ollama
```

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

## Stack

Python 3.12, FastAPI, SQLAlchemy 2 (async) + Alembic, Postgres 16, S3 API (MinIO locally), Pydantic v2, uv, pytest, Docker Compose, GitHub Actions.

## License

[MIT](LICENSE)
