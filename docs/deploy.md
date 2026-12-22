# Deploying InvoiceFlow AI

How to run the hosted demo on one machine with Docker: a small VPS from any provider is enough. Nothing here depends on a vendor: Docker, Compose, Caddy for HTTPS, and the S3 API. To try the app on your own machine instead, see [try-it.md](try-it.md).

This repository is a public reference implementation, separate from any client deployment. The setup below is what a public demo needs; [What it does not cover](#what-it-does-not-cover) lists what a real production deployment would add.

## What runs

[`docker-compose.prod.yml`](../docker-compose.prod.yml) starts:

| Service | What it does |
|---|---|
| `caddy` | HTTPS on ports 80 and 443, the only ports published. Gets and renews certificates by itself. `APP_DOMAIN` goes to the app, `FILES_DOMAIN` to the bundled storage. Config: [`deploy/Caddyfile`](../deploy/Caddyfile). |
| `api` | The web app and the JSON API. |
| `worker` | Processes uploads: extraction, checks, routing. Deletes expired visitor sandboxes once an hour. |
| `migrate` | One-off on every start: `alembic upgrade head`. `api` and `worker` wait for it. |
| `db` | Postgres 16. Profile `db`. |
| `minio`, `storage-init` | S3-compatible storage and its bucket. Profile `minio`. |
| `seed-demo` | One-off: loads the demo tenant if it has no documents. Profile `demo`. |

`api`, `worker` and the one-offs use one image, built from the checkout, with a read-only filesystem and no Linux capabilities. Database and storage ports are not published; there is no database UI.

`COMPOSE_PROFILES` in `.env.prod` (default `db,minio,demo`) chooses the bundled parts: leave `db` out for an external Postgres, `minio` for an external S3, `demo` for an instance without the demo.

## 1. A machine and two names

- A Linux machine with Docker Engine and the Compose plugin (`docker compose version`). 2 GB of RAM is enough; the LLM is a hosted API, not on the machine.
- Two DNS records pointing at it (A, and AAAA if it has IPv6): `APP_DOMAIN`, for example `invoices.example.com`, and `FILES_DOMAIN`, for example `files.invoices.example.com`. The second serves stored PDFs for the preview and download links. With an external S3 that serves its own HTTPS, it is not needed.
- A firewall that allows only 22 (SSH), 80 and 443. Docker publishes only Caddy's ports.

## 2. Configure

```bash
git clone https://github.com/vasylpiasetskyi/invoiceflow-ai.git
cd invoiceflow-ai
cp .env.prod.example .env.prod
chmod 600 .env.prod
```

Edit `.env.prod` and change every value marked `CHANGE`: the two domains, `POSTGRES_PASSWORD`, `S3_SECRET_KEY` and `LLM_API_KEY`. Make secrets with `openssl rand -hex 32`; hex is safe inside the database URL that Compose builds from them. All settings are in the [reference](#settings-reference) below.

Set a monthly spending limit in your LLM provider's account too. `LLM_DAILY_SPEND_CAP_USD` (1.00 in the example) is the app's own guard; only the provider can enforce a hard stop.

The commands below are long; an alias helps:

```bash
alias dc='docker compose -f docker-compose.prod.yml --env-file .env.prod'
```

## 3. First start

```bash
dc up -d --build
dc ps
```

The first start builds the image, creates the database and the bucket, and loads the demo. Caddy asks for certificates as soon as the names resolve to the machine; `dc logs caddy` shows it. Then open `https://APP_DOMAIN` and click **View demo**.

To check it the way CI does: `deploy/smoke-test.sh` (it reads `.env.prod`) checks the HTTPS redirect, `/health`, the landing page, "View demo", the document list and a PDF preview through `FILES_DOMAIN`.

`https://APP_DOMAIN/ready` also checks the database, storage and the LLM endpoint; `"llm_budget": "paused"` there means today's spend cap is reached.

## 4. An admin

```bash
dc exec -it api invoiceflow create-admin --email you@example.com
```

It asks for a password twice (at least 12 characters) and prints an API key for Postman. The admin's tenant is `workspace`, not `demo`, since every visitor of "View demo" sees the demo tenant. To import the synthetic suppliers and purchase orders into it, see step 2 of [try-it.md](try-it.md#2-your-own-uploads-with-a-local-model) (with `dc` instead of `docker compose`). There is no sign-up; more users come from `invoiceflow create-user`.

## 5. Visitor uploads (optional)

With `DEMO_UPLOADS_ENABLED=true`, the landing page offers "Try it with your own PDF". Each visitor gets a private sandbox: a tenant of its own, deleted with its files after `SANDBOX_RETENTION_HOURS`. Limits per sandbox and per client address per UTC day are in the reference. Every sandbox page says not to upload real invoices or personal data. Sandbox uploads stop while the spend cap is reached.

The per-address limits and the sign-in limit need the client's real address. Caddy sends it in `X-Forwarded-For`, and the app trusts that header only from the Compose network (`FORWARDED_ALLOW_IPS` is set to `APP_SUBNET`). Never set it to `*` while the app's port can be reached without Caddy: anyone could then pick their own address. Docker keeps a remote client's address for IPv4. If the machine has IPv6 but Docker's network does not, IPv6 visitors reach Caddy through Docker's proxy and all show up with one address, the network gateway: check the access log (`dc logs api`). Either enable IPv6 in Docker or publish no AAAA record.

## Updating

```bash
git pull
dc up -d --build
```

`migrate` runs before the new `api` and `worker` start. The worker finishes its current job before it stops (up to 7 minutes).

With an image from a registry instead of a build on the machine, set `IMAGE` in `.env.prod`, then `dc pull api && dc up -d`.

## Backups

The database holds everything but the PDFs; the bucket holds the PDFs.

```bash
# Database: a compressed dump, safe while the app runs
dc exec -T db pg_dump -U invoiceflow -Fc invoiceflow > invoiceflow-$(date +%F).dump

# Restore into an empty database (stop api and worker first)
dc stop api worker
dc exec -T db pg_restore -U invoiceflow -d invoiceflow --clean --if-exists < invoiceflow-2026-01-31.dump
dc start api worker

# Bundled storage: copy the volume while MinIO is stopped (previews fail meanwhile)
dc stop minio
docker run --rm -v invoiceflow-prod_miniodata:/data:ro -v "$PWD":/backup alpine \
  tar czf /backup/minio-$(date +%F).tgz -C /data .
dc start minio
```

Keep copies off the machine. With an external Postgres or S3, use the provider's backups instead. The demo itself needs no backup: `seed-demo --reset` rebuilds it.

## Swapping parts

All by env, in `.env.prod`; no file changes.

- **External Postgres.** Remove `db` from `COMPOSE_PROFILES` and set `DATABASE_URL=postgresql+psycopg://user:password@host:5432/dbname` (URL-encode special characters in the password).
- **External S3** (AWS S3, Cloudflare R2, Backblaze B2 and others). Create the bucket there, remove `minio` from `COMPOSE_PROFILES`, and set `S3_ENDPOINT_URL` (empty for AWS), `S3_PUBLIC_ENDPOINT_URL` (usually the same), `S3_REGION`, `S3_BUCKET`, `S3_ACCESS_KEY` and `S3_SECRET_KEY`. The browser loads the PDF preview from `S3_PUBLIC_ENDPOINT_URL`. `FILES_DOMAIN` can be removed.
- **Another LLM.** Any OpenAI-compatible endpoint: `LLM_BASE_URL`, `LLM_MODEL`, `LLM_API_KEY`. With a spend cap, the model needs a price in [`src/invoiceflow/llm/prices.toml`](../src/invoiceflow/llm/prices.toml), or the worker refuses to start and names the model.
- **No demo.** Remove `demo` from `COMPOSE_PROFILES`. A demo already loaded stays until `invoiceflow seed-demo --reset` or a new database.

## Commands

Run with `dc exec api invoiceflow ...`:

| Command | What it does |
|---|---|
| `create-admin --email E [--tenant T]` | An admin who can sign in, with an API key. |
| `create-user --email E --role admin\|viewer --tenant T` | A user with an API key only. |
| `set-password --email E` | Set or change a password. |
| `import-master-data --tenant T --suppliers F --purchase-orders F` | Create or update a tenant's suppliers and purchase orders. |
| `seed-demo [--reset]` | Load the demo if empty; `--reset` deletes every demo document first. |
| `cleanup-sandboxes` | Delete expired visitor sandboxes now (the worker does it hourly). |
| `cleanup-orphans [--dry-run]` | Delete stored files that no document points to (left by an upload that died halfway). |

## Settings reference

The app reads its settings from environment variables. In production they come from `.env.prod`; for local development from `.env` ([`.env.example`](../.env.example)). Durations are in the unit the name says.

### Compose and Caddy

Read by `docker-compose.prod.yml`, not by the app.

| Variable | Default | What it does |
|---|---|---|
| `COMPOSE_PROFILES` | `db,minio,demo` in the example | Which bundled parts run. |
| `APP_DOMAIN` | required | The app's public name. `localhost` makes Caddy use its own local CA. |
| `FILES_DOMAIN` | `files.localhost` | Public name of the bundled storage. |
| `POSTGRES_USER`, `POSTGRES_PASSWORD`, `POSTGRES_DB` | required with `db` | The bundled database; `DATABASE_URL` is built from them unless set. |
| `APP_SUBNET` | `172.28.0.0/24` | The Compose network, and the only addresses trusted to send `X-Forwarded-For`. Change it if it clashes with a network on the machine. |
| `IMAGE` | `invoiceflow:prod` | The app image: built from the checkout, or pulled from a registry. |

The development file, `docker-compose.yml`, also reads `LLM_BASE_URL_IN_DOCKER` (the LLM endpoint as the containers see it, default the host's Ollama) and the host ports `API_PORT`, `POSTGRES_PORT`, `MINIO_PORT`, `MINIO_CONSOLE_PORT` and `ADMINER_PORT`.

### Database and storage

| Variable | Default | What it does |
|---|---|---|
| `DATABASE_URL` | built from `POSTGRES_*` | `postgresql+psycopg://user:password@host:5432/db`. |
| `S3_ENDPOINT_URL` | `http://minio:9000` | The S3 API the app calls. Empty means AWS S3. |
| `S3_PUBLIC_ENDPOINT_URL` | `https://FILES_DOMAIN` | The host that download and preview links are signed for. |
| `S3_BUCKET` | required | The bucket for uploaded PDFs. |
| `S3_ACCESS_KEY`, `S3_SECRET_KEY` | required | Storage keys; also the bundled MinIO's root user and password. |
| `S3_REGION` | `us-east-1` | The bucket's region. |

### LLM and spend

| Variable | Default | What it does |
|---|---|---|
| `LLM_PROVIDER` | `openai_compatible` | `openai` for the OpenAI API, `openai_compatible` for Ollama and similar servers. |
| `LLM_BASE_URL` | required | The OpenAI-compatible endpoint. |
| `LLM_MODEL` | required | The model name the endpoint knows. |
| `LLM_API_KEY` | none | The endpoint's key; Ollama needs none. |
| `LLM_REASONING_EFFORT` | none | Sent as `reasoning_effort` when set; `none` keeps Qwen 3.5 from spending its output on thinking. |
| `LLM_TEMPERATURE` | `0` | `default` sends none, for models that accept only their own. |
| `LLM_MAX_OUTPUT_TOKENS` | `4096` | Most tokens per answer. |
| `LLM_TIMEOUT_SECONDS` | `180` | Per call; a job is at most two calls. |
| `LLM_DAILY_SPEND_CAP_USD` | none (no cap) | Most the instance spends on LLM calls per UTC day, over all tenants. At the cap the worker takes no jobs until 00:00 UTC; the job in progress finishes, so the day can go over by one job. Needs a price for `LLM_MODEL`. |

### Web, sign-in and proxy

| Variable | Default | What it does |
|---|---|---|
| `SESSION_COOKIE_SECURE` | `true` (forced on in production) | Send the session cookie over HTTPS only. |
| `SESSION_MAX_AGE_HOURS` | `12` | How long a sign-in lasts. |
| `LOGIN_MAX_FAILURES_PER_EMAIL` | `5` | Failed sign-ins per email in the window. |
| `LOGIN_MAX_FAILURES_PER_IP` | `20` | Failed sign-ins per client address in the window. |
| `LOGIN_WINDOW_MINUTES` | `15` | The window for both. |
| `FORWARDED_ALLOW_IPS` | `127.0.0.1` (`APP_SUBNET` in production) | Addresses or networks allowed to send `X-Forwarded-For`. Never `*` while the app's port is reachable without the proxy. |
| `LOG_LEVEL` | `INFO` | `DEBUG`, `INFO`, `WARNING` or `ERROR`. Logs are JSON lines on stdout. |
| `READINESS_TIMEOUT_SECONDS` | `2` | Time each `/ready` probe (database, storage, LLM) may take. |

### Uploads and the queue

| Variable | Default | What it does |
|---|---|---|
| `MAX_UPLOAD_BYTES` | `5242880` (5 MB) | Larger files are refused before storage. |
| `MAX_UPLOAD_PAGES` | `10` | PDFs with more pages are refused. |
| `DOWNLOAD_URL_SECONDS` | `300` | How long a download or preview link works. |
| `EXPORT_MAX_DOCUMENTS` | `10000` | Most documents in one export. |
| `JOB_MAX_ATTEMPTS` | `5` | Tries before a failing job is dead and its document `failed`. |
| `JOB_VISIBILITY_SECONDS` | `600` | How long a claimed job stays locked to one worker; more than 2 x `LLM_TIMEOUT_SECONDS`. |
| `JOB_RETRY_BASE_SECONDS`, `JOB_RETRY_MAX_SECONDS` | `10`, `600` | Retry delay: doubles per attempt up to the max, with jitter. |
| `WORKER_POLL_SECONDS` | `1` | How often an idle worker looks at the queue. |

### Business checks

| Variable | Default | What it does |
|---|---|---|
| `CHECK_AMOUNT_TOLERANCE` | `0.01` | Amounts may differ by this much (rounding). |
| `CHECK_MAX_INVOICE_AGE_DAYS` | `365` | Older invoice dates fail the date check. |
| `CHECK_MAX_PAYMENT_TERM_DAYS` | `120` | Longer payment terms fail the date check. |
| `PO_QUANTITY_TOLERANCE_PERCENT` | `5` | How far a billed quantity may exceed the PO. |
| `PO_PRICE_TOLERANCE_PERCENT` | `2` | How far a unit price may exceed the PO. |
| `DUPLICATE_WINDOW_DAYS` | `7` | Same supplier and total within this many days is a possible duplicate. |

### Demo and visitor sandboxes

| Variable | Default | What it does |
|---|---|---|
| `DEMO_DATASET_DIR`, `DEMO_RUN_FILE` | set by the image | What `seed-demo` loads: the synthetic dataset and a recorded eval run. |
| `DEMO_UPLOADS_ENABLED` | `false` | Offer visitors a private sandbox for their own PDFs. |
| `SANDBOX_MAX_FILES` | `3` | Files per sandbox. |
| `SANDBOX_MAX_FILES_PER_IP_PER_DAY` | `10` | Files per client address per UTC day, over all its sandboxes. |
| `SANDBOX_MAX_PER_IP_PER_DAY` | `3` | Sandboxes per client address per UTC day. |
| `SANDBOX_RETENTION_HOURS` | `24` | Hours until a sandbox and its files are deleted; 24 to 168. |

## What it does not cover

One machine runs everything: if it is down, the demo is down. A real production deployment would add at least: managed or replicated Postgres with point-in-time recovery, backups that run on a schedule and are tested by restoring, metrics and alerts (queue depth, failed jobs, spend), log storage outside the machine, an image built and scanned in CI and pulled by digest, secrets in a secret store instead of a file, and SSO instead of passwords.
