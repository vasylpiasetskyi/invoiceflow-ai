# One image for every process: api, worker, migrations, bucket setup and the demo seed.
# Build: docker build -t invoiceflow .

# --- build stage: install locked dependencies and the app into /app/.venv ---
FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016 AS build

COPY --from=ghcr.io/astral-sh/uv:0.10.9 /uv /usr/local/bin/uv

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/app/.venv

WORKDIR /src

# Dependencies first: this layer is reused until pyproject.toml or uv.lock changes.
COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-default-groups --no-install-project

# Then the app itself, installed as a regular (non-editable) package.
COPY LICENSE ./
COPY src ./src
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-default-groups --no-editable

# --- runtime stage: no uv, no build tools, no source tree ---
FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016 AS runtime

RUN useradd --system --uid 10001 --user-group --no-create-home app

COPY --from=build /app/.venv /app/.venv
COPY alembic.ini /app/alembic.ini

# Demo data for `invoiceflow seed-demo`: the synthetic invoices (about 1 MB) and the
# recorded answers of one eval run. Only these files; the rest of evals/ stays out.
COPY evals/dataset/v1/documents/*.pdf /app/demo/dataset/documents/
COPY evals/dataset/v1/suppliers.json evals/dataset/v1/purchase_orders.json /app/demo/dataset/
COPY evals/runs/v1-qwen3.5-9b.jsonl /app/demo/

ENV PATH=/app/.venv/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    DEMO_DATASET_DIR=/app/demo/dataset \
    DEMO_RUN_FILE=/app/demo/v1-qwen3.5-9b.jsonl

WORKDIR /app
USER app
EXPOSE 8000

# --no-proxy-headers: the app reads X-Forwarded-For itself, from FORWARDED_ALLOW_IPS.
CMD ["uvicorn", "invoiceflow.api.app:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000", "--no-proxy-headers"]
