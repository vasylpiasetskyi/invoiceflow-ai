# M0 task plan: Skeleton

Source of truth: `docs/PLAN.md`, section M0 (about 6 h, week 1). This file only breaks M0 into tasks. It does not change scope.

**Done when (from PLAN.md):** fresh clone, `docker compose up`, `/ready` returns ok with Ollama running, CI green.

## Decisions to confirm before coding

1. **Async SQLAlchemy 2 from the start** (`create_async_engine`, `AsyncSession`, `async def` endpoints) with the `psycopg` v3 driver, which supports both async and sync. Reason: the app is I/O-bound (DB, S3, LLM calls), and moving from sync to async later would touch every repository and test. Rules: one session per request (FastAPI dependency) and one per worker job; `expire_on_commit=False`; no lazy loading (relationships load explicitly with `selectinload`).
2. **`boto3` for S3, behind a storage adapter, called through `anyio.to_thread.run_sync`.** It is the standard client, works with MinIO and any S3, and has good type stubs. The adapter hides the thread offload, so switching to an async S3 client later changes one file.
3. **Readiness probes use plain calls:** `SELECT 1`, S3 `head_bucket`, and `GET {LLM_BASE_URL}/models` through `httpx`. The LLM probe works for Ollama and for hosted OpenAI-compatible APIs.
4. **Worker service is not in M0.** PLAN.md lists only `api` in M0. The worker arrives in M3 with the same image.
5. **Dev Python tools:** `ruff`, `mypy`, `pytest`, `pytest-cov` not needed yet. Add only what M0 uses.

## Tasks

Each task is one small commit. Tests ship with the code.

### T1. Repo hygiene (about 0.3 h)
- `.gitignore` (Python, `.env`, `.venv`, caches, editor files). `.claude/settings.local.json` is ignored.
- `LICENSE` (MIT, Vasyl Piasetskyi, 2026).
- Check `git config user.email` is personal. Already checked: it is the personal Gmail address. Re-check before the first commit.
- Commit existing `CLAUDE.md` and `docs/` as the first commit.

### T2. Python project and tooling (about 0.7 h)
- `uv init --package`, Python 3.12 pinned in `.python-version` and `pyproject.toml`.
- Layout: `src/invoiceflow/__init__.py`, `tests/unit/`, `tests/integration/`.
- Dependencies: `fastapi`, `uvicorn`, `pydantic-settings`, `sqlalchemy`, `psycopg[binary]`, `alembic`, `boto3`, `httpx`.
- Dev group: `ruff`, `mypy`, `pytest`, `boto3-stubs[s3]`.
- Config in `pyproject.toml`: ruff (lint + format), `mypy --strict` on `src`, pytest paths and an `integration` marker. Async tests use the `anyio` pytest plugin (already installed with FastAPI), so no `pytest-asyncio`.
- Check: `uv run ruff check . && uv run ruff format --check . && uv run mypy src && uv run pytest` passes on the empty package.

### T3. Settings (about 0.6 h)
- `src/invoiceflow/settings.py`: `Settings(BaseSettings)` with `DATABASE_URL`, `S3_ENDPOINT_URL`, `S3_BUCKET`, `S3_ACCESS_KEY`, `S3_SECRET_KEY`, `S3_REGION`, `LLM_PROVIDER`, `LLM_BASE_URL`, `LLM_MODEL`, `LLM_API_KEY`, `LOG_LEVEL`.
- Secrets use `SecretStr`. Cached `get_settings()`.
- `.env.example` with local defaults: Postgres and MinIO dev credentials (clearly dev-only), `LLM_PROVIDER=openai_compatible`, `LLM_BASE_URL=http://host.docker.internal:11434/v1`, `LLM_MODEL` set to a placeholder with a comment to use the Qwen tag pulled in Ollama.
- Tests: defaults load from env, missing required value fails, secrets are not shown in `repr`.

### T4. API app, `/health`, `/ready` (about 1.2 h)
- `src/invoiceflow/api/app.py`: `create_app()` factory. JSON logs to stdout.
- `GET /health`: process only, always `200 {"status": "ok"}`.
- `GET /ready`: runs three probes (`db`, `storage`, `llm`) with short timeouts. Returns `200` if all pass, `503` if any fail. Body lists each probe with `ok` and a short error text. No secrets or URLs with credentials in the output.
- Probes live in `src/invoiceflow/health/probes.py` behind a small `Probe` protocol so tests can swap them.
- Tests (unit, no network): `/health` ok; `/ready` all ok -> 200; one failing probe -> 503 with the right body; probe timeout is handled. LLM probe tested with `httpx.MockTransport`.

### T5. Alembic (about 0.6 h)
- `alembic init -t async` under `src/invoiceflow/db/migrations`, `alembic.ini` reads the URL from settings (no URL in the file).
- `src/invoiceflow/db/session.py`: async engine, `async_sessionmaker`, and a `get_session` FastAPI dependency.
- One empty first migration (`0001_initial`), no tables.
- Run as a separate command: `uv run alembic upgrade head`, and as a one-off Compose service.
- Integration test (real Postgres): `upgrade head` then `downgrade base` works, `alembic_version` exists.

### T6. Docker image and Compose (about 1.2 h)
- `Dockerfile`: multi-stage with `uv`, non-root user, one image for api (worker later). No secrets baked in.
- `docker-compose.yml` services:
  - `db`: Postgres 16, healthcheck, volume.
  - `minio`: with healthcheck, volume.
  - `minio-init`: creates the bucket, then exits.
  - `migrate`: one-off, runs `alembic upgrade head` after `db` is healthy.
  - `api`: depends on `migrate` finished and `minio-init` finished. Gets `extra_hosts: ["host.docker.internal:host-gateway"]`. Port from env.
- All values come from `.env` (copied from `.env.example`). No hardcoded hosts in the image.
- Manual check on this machine: `docker compose up`, `curl /health`, `curl /ready` is `200` with Ollama running and `503` with a clear `llm` error when Ollama is stopped.

### T7. GitHub Actions CI (about 0.8 h)
- `.github/workflows/ci.yml`, on push and pull request.
- Job `lint`: `ruff check`, `ruff format --check`.
- Job `types`: `mypy src`.
- Job `tests`: Postgres 16 service container, runs unit and integration tests. No real LLM and no MinIO needed (probe tested with fakes and mock transport).
- Use `astral-sh/setup-uv` with cache. Pin action versions.
- Not in M0: compose smoke test in CI (needs a fake LLM endpoint). Can be added later if useful.

### T8. README stub and plan update (about 0.4 h)
- `README.md`: one sentence on what it will do, a clear "portfolio project in progress, not finished" line, quick start (`cp .env.example .env`, `docker compose up`, `/ready`), pointer to `docs/PLAN.md`. No numbers, no claims.
- Tick the M0 boxes in `docs/PLAN.md` only after each criterion is verified.

## Verification before calling M0 done

- [ ] Local: ruff, mypy, pytest all green, with output checked.
- [ ] Fresh clone in a temp dir: `cp .env.example .env`, `docker compose up`, `/ready` returns `200` with Ollama running.
- [ ] `/ready` returns `503` with the `llm` probe failing when Ollama is stopped.
- [ ] CI green on GitHub. This needs a push, so I will ask you first.
- [ ] No secrets, no employer or client names, no `.env` in git.

## Risks and notes

- **CI needs a remote.** There is no remote yet (to be confirmed). I will not push or create a repo unless you ask.
- **Ollama on Linux:** it listens on `127.0.0.1` by default. For the container to reach it through `host-gateway`, Ollama may need `OLLAMA_HOST=0.0.0.0`. I will document this in the README and test it on your machine.
- **Time:** estimate above totals about 5.6 h against the 6 h budget. Docker and CI debugging are the usual overruns.
