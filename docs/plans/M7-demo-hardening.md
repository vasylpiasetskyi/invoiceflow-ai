# M7 task plan: demo hardening and deploy readiness

Source of truth: `docs/PLAN.md`, section M7. This file only breaks M7 into tasks. It does not change scope.

**Done when (from PLAN.md):** the prod compose file runs from a clean machine with only env vars changed, the spend cap stops processing in a test, and a fresh clone shows the seeded demo after `docker compose up` with no other command.

M7 makes the project easy to try, safe to put on the internet, and easy to host anywhere. A fresh clone shows the demo after one command, and a short guide takes a reader from there to their own PDFs. A daily budget stops LLM spending before it surprises anyone. Visitors may, if the operator turns it on, try their own PDFs in a sandbox that deletes itself. A production compose file with Caddy runs the same image on any machine with Docker. No deploy target is chosen yet, so every done criterion is checked locally with the production compose file.

## Decisions

1. **Spend ledger.** Every LLM call the worker makes is written to a new table `llm_calls` as soon as it returns: time, tenant, document, model, input and output tokens, cost (from the committed price table). Calls that fail validation count too, and so do the calls of a job that later fails. Today, cost is stored per extraction only, so the calls of a job that fails after a billed attempt are lost; the ledger closes that gap. The per-extraction figures stay as they are for the reports.
2. **Daily cap.** `LLM_DAILY_SPEND_CAP_USD` (unset by default, so local development with Ollama is never paused). Before it claims a job, the worker sums today's `llm_calls` cost (UTC day, all tenants). At or over the cap it claims nothing, logs once that processing is paused, and checks again on its normal poll; jobs stay `queued` and no attempt is used. Processing resumes by itself the next UTC day. A job already started finishes, so one job (at most two calls) can go over the cap; the docs say so.
   - **No price, no start.** With a cap set, the worker refuses to start if the configured model has no entry in the price table, with a message that names the model. Without this, an unpriced hosted model would cost money and count as 0.
   - **Provider limit.** The cap is the app's own guard. `docs/deploy.md` also tells the operator to set a hard monthly limit in the hosted provider's account, since only the provider can enforce one; that is a manual step, not code.
3. **"Paused" message.** While the cap is reached: a banner on the landing page and every signed-in page ("Processing is paused until 00:00 UTC: the demo's daily LLM budget is used up. Uploaded invoices wait in the queue and are processed then."); the upload page says the same before a file is chosen; `/ready` stays `200`, since the service is up, but its JSON gets `"llm_budget": "paused"`. The check reads the same sum as the worker, through one function.
4. **Client IP behind a proxy.** The login rate limit and the sandbox limits count by client IP, which behind Caddy is Caddy's address. The app applies uvicorn's proxy headers middleware itself, trusting `X-Forwarded-For` only from the addresses or networks in `FORWARDED_ALLOW_IPS` (default `127.0.0.1`, as in uvicorn); the image runs uvicorn with `--no-proxy-headers`, so there is one place that reads the header, and tests cover it. The production compose file publishes only Caddy's ports, so it sets the API's trusted addresses to the Compose network. `docs/deploy.md` explains why this must not be `*` when the API port is reachable directly.
5. **Visitor uploads (sandbox), only when `DEMO_UPLOADS_ENABLED=true`.**
   - On the demo, a visitor sees "Try it with your own PDF". It creates a **sandbox tenant** for that visitor: a new tenant with `expires_at` (now + `SANDBOX_RETENTION_HOURS`, default 24) and the client IP it was created from, one `admin` user with no password and no API key, and a session for that user. The demo's suppliers and purchase orders are copied in, so the dataset's invoices get the same checks as in the demo.
   - The visitor can upload, follow the status, and review, only in that sandbox. Other tenants stay out of reach by the usual tenant rule; nothing new is needed for that.
   - Limits, all from config and each tested: files per sandbox (`SANDBOX_MAX_FILES`, default 3); files per IP address per day across all its sandboxes (`SANDBOX_MAX_FILES_PER_IP_PER_DAY`, default 10); sandboxes per IP address per day (`SANDBOX_MAX_PER_IP_PER_DAY`, default 3). The usual size, page and type guards still apply. A refused upload says which limit and when it resets. Uploads are refused while the spend cap is reached, so a visitor is not left waiting until tomorrow.
   - A banner on every sandbox page: "Your sandbox and its files are deleted 24 hours after you opened it. Do not upload real invoices or personal data." The upload page repeats it next to the drop zone.
   - With `DEMO_UPLOADS_ENABLED=false` (the default) there is no button, and `POST /sandbox` is `404`.
6. **Sandbox cleanup.** `invoiceflow cleanup-sandboxes` deletes every expired sandbox tenant: its stored files first, then its rows (documents, jobs, extractions, corrections, audit events, sessions, users, master data, the tenant). The worker runs it once an hour too, so nothing else needs scheduling. Only tenants with `expires_at` in the past are touched; the demo tenant and normal tenants have no `expires_at`. Their LLM calls stay in the spend ledger. `SANDBOX_RETENTION_HOURS` is at least 24: a sandbox opened today then still exists at the end of the day, so the per-address count of sandboxes stays exact.
7. **Production compose file.** `docker-compose.prod.yml`, next to the dev file:
   - Services: `caddy` (the only one with published ports, 80 and 443), `api`, `worker`, `migrate` and `storage-init` (one-off, as in dev), `db` (Postgres 16) and `minio`. No Adminer, no published database or storage ports.
   - One image for `api`, `worker`, `migrate`, `storage-init` and the CLI, built from this repo (`IMAGE` can point at a pushed image instead). `restart: unless-stopped`, health checks, logs to stdout.
   - `deploy/Caddyfile`: `{$APP_DOMAIN}` proxies to the API; `{$FILES_DOMAIN}` proxies to MinIO with the original `Host` header, so presigned links stay valid and the PDF preview works over HTTPS. Caddy gets the certificates itself. HSTS on both.
   - **Swaps by env only.** External S3 (AWS, R2, B2 and others): set `S3_ENDPOINT_URL`, `S3_PUBLIC_ENDPOINT_URL`, region and keys, and leave MinIO out with `COMPOSE_PROFILES` (MinIO and its init are in the `minio` profile, on by default in the example). External Postgres: set `DATABASE_URL` and leave out the `db` profile the same way. LLM: any OpenAI-compatible endpoint by `LLM_BASE_URL`, `LLM_MODEL`, `LLM_API_KEY`.
   - `.env.prod.example` with every value production needs, secrets as placeholders, and `SESSION_COOKIE_SECURE=true`.
8. **Deploy docs.** `docs/deploy.md`: a VPS with Docker, DNS for two names, the firewall (only 80 and 443), first start, seeding the demo, creating an admin, updating, backups (`pg_dump`, and the bucket), the provider spend limit, swapping S3 and the LLM, and an env var reference. A test fails when a setting in `Settings` is missing from the reference or from `.env.example`, so the docs cannot fall behind the code.
9. **CI.** A new job builds the image and starts the production compose file with `APP_DOMAIN=localhost` (Caddy then uses its local CA), lets the seed service load the demo, and checks over HTTPS that `/health` answers, the landing page loads, and "View demo" opens the list. No LLM is needed.
10. **Demo seeded on first start.** Both compose files get a one-off `seed-demo` service that runs `invoiceflow seed-demo` after `migrate` and `storage-init` finish. That command already does nothing when the demo tenant has documents, so a restart never reloads or duplicates anything, and `--reset` stays a manual command. It replays the recorded run, so it needs no LLM. In the prod file the service is in the `demo` profile (on in `.env.prod.example`), so an operator who wants an empty instance leaves it out.
11. **`invoiceflow create-admin`.** One command instead of `create-user` plus `set-password`: `invoiceflow create-admin --email you@example.com [--tenant workspace] [--stdin]`. It asks for the password twice (or reads one line from stdin), checks it with the existing strength rule, creates the `admin` user and sets the password in one transaction, and prints where to sign in and the API key for Postman. The default tenant is `workspace`, not `demo`: "View demo" visitors see every document in the demo tenant, so an admin's uploads there would be public on a hosted instance, and `seed-demo --reset` would delete them. An empty tenant has no suppliers or purchase orders, so the try-it guide shows how to import the synthetic ones. In Docker: `docker compose run --rm api invoiceflow create-admin --email you@example.com`. `create-user` and `set-password` stay for scripts and other roles.
12. **Try-it guide.** `docs/try-it.md`, linked from the top of the README, in three steps that build on each other:
    1. **Look around, no LLM:** clone, `cp .env.example .env`, `docker compose up`, open the app, click "View demo".
    2. **Your own PDFs with a local model:** install Ollama, pull the Qwen model the reports used, run `create-admin`, sign in, upload. What to expect from a small local model (slower, more documents sent to review), with a link to the quality report for the measured numbers.
    3. **A hosted model:** set `LLM_BASE_URL`, `LLM_MODEL` and `LLM_API_KEY`, set `LLM_DAILY_SPEND_CAP_USD`, and note that the model needs an entry in the price table.
    It ends with how to reset the demo, how to stop and remove everything (`docker compose down -v`), and common problems (Ollama not reachable from the container, ports in use). Synthetic sample PDFs to try are named (from `evals/dataset/`), since nobody should upload real invoices.

## Tasks

Each task is one small commit. Tests ship with the code. Integration tests use a real Postgres in Docker and the in-memory storage; no test calls a real LLM.

### T1. Demo seeded on first start, and `create-admin`
- The `seed-demo` one-off service in `docker-compose.yml`; `invoiceflow create-admin`; the command list in `CLAUDE.md` and the README quick start updated.
- Tests: `create-admin` creates an admin with a working password and an API key; a weak password, a mismatch between the two entries, and an existing email are refused with a message and create nothing; `seed-demo` run twice leaves the demo unchanged (already covered; checked, not duplicated). By hand once: `docker compose up` on an empty volume shows the demo.

### T2. Spend ledger and daily cap
- `llm_calls` table and migration; the extractor reports each call as it returns; the worker writes it. `LLM_DAILY_SPEND_CAP_USD`; the worker pauses at the cap; it refuses to start with a cap and an unpriced model.
- Integration tests: every call of a job is in the ledger, also when validation fails and when the job fails later; at the cap the worker claims nothing, the job stays `queued` with its attempts unchanged and the fake provider gets no call; the next UTC day it runs (injected clock); a cap with an unpriced model stops the worker at start; no cap, no pause.

### T3. "Paused" message
- Banner on the landing and signed-in pages, the note on the upload page, `"llm_budget"` in `/ready`; one function for "is it paused".
- Tests: below the cap, none of them show; at the cap, all of them do; `/ready` stays `200`.

### T4. Client IP behind a proxy
- The proxy headers middleware in the app, from `FORWARDED_ALLOW_IPS`; `--no-proxy-headers` in the image's command; the setting documented, and set in the prod compose file (T7).
- Tests: with the proxy trusted, the login rate limit counts the forwarded address; with it untrusted, a forged `X-Forwarded-For` is ignored.

### T5. Visitor sandbox
- Tenant `expires_at` and `created_from_ip` (migration); `DEMO_UPLOADS_ENABLED` and the sandbox limits; `POST /sandbox`; master data copied; banners.
- Integration tests: disabled means no button and `404`; a sandbox gets its own tenant, an admin session and the demo's master data; each limit refuses with its message (files per sandbox, files per IP per day, sandboxes per IP per day); uploads are refused at the spend cap; a sandbox user cannot see the demo tenant or another sandbox; CSRF and the same-origin check on `POST /sandbox`.

### T6. Sandbox cleanup
- `invoiceflow cleanup-sandboxes`; the worker runs it hourly.
- Integration tests: an expired sandbox loses its files and every row; an unexpired sandbox, the demo tenant and a normal tenant are untouched; a second run does nothing.

### T7. Production compose file
- `docker-compose.prod.yml`, `deploy/Caddyfile`, `.env.prod.example`, the `minio`, `db` and `demo` profiles; the CI job of decision 9.
- Checked by the CI job, and by hand once: the PDF preview over HTTPS through the files domain.

### T8. Deploy docs and try-it guide
- `docs/deploy.md` and `docs/try-it.md`; the README links to both from the quick start (the "What production would add" section is M8's README work); the env var reference test.
- Steps 1 and 2 of the try-it guide are followed once, word for word, from a clean clone; anything that does not work as written is fixed in the guide or the code.

### T9. Verification
- A clean clone in an empty directory with the dev compose file: `docker compose up` alone shows the demo, and `create-admin` lets you sign in and upload.
- A clean clone in an empty directory, with only `.env.prod` filled in, started with the production compose file: the demo loads, an admin uploads and reviews, the PDF preview works, a visitor sandbox works and is cleaned up, and the cap pauses processing (with a tiny cap and a priced fake model).
- Tick the M7 boxes in PLAN.md.

## Verification before calling M7 done

- [ ] ruff, mypy, pytest green; CI green on the branch, including the prod compose job; no test calls a real LLM.
- [ ] An integration test shows the spend cap stopping processing, and processing resuming the next day.
- [ ] Each sandbox guard has a test that refuses past its limit.
- [ ] The production compose file runs from a clean clone with only env vars changed.
- [ ] A fresh clone shows the seeded demo after `docker compose up` with no other command.
- [ ] `docs/try-it.md` steps 1 and 2 work as written from a clean clone.
- [ ] `docs/deploy.md` covers every setting (checked by a test).

## Open questions

1. **Default limits.** Proposed: cap unset by default and `1.00` USD a day in `.env.prod.example`; 3 files per sandbox, 10 files per IP per day, 3 sandboxes per IP per day, 24 hours retention. All are env vars, so they only set the starting point.
2. **MinIO in production.** Proposed: on by default in the prod compose file, so one machine runs everything; an external S3 is one env change away. The alternative is to require an external S3 and keep the prod file smaller.
3. **Where the image comes from.** Proposed: built on the machine from a clone of the repo, so no registry or publishing workflow is needed yet. Publishing to a registry from CI can come with a chosen deploy target.

## Risks and notes

- **Cap overshoot.** The cap is checked before each job, not before each call, so the last job of the day can go over by its own cost (at most two calls). With hosted prices of a fraction of a cent per invoice, this is small; the docs state it.
- **IP limits are soft.** Visitors behind one network share an address, and a determined visitor can change address. The limits keep casual use cheap; the spend cap is the hard stop.
- **Files domain.** The PDF preview and downloads need a second DNS name for the storage endpoint. With an external S3 that serves its own HTTPS, the second name is not needed.
- **Scope.** PLAN.md lists visitor upload second when scope must shrink (after OCR). If M7 runs long, T5 and T6 (sandbox and its cleanup) are cut first; the first-start seed, `create-admin`, the spend cap, the prod compose file and both docs stay.
- **Not in M7.** Invite links and any admin settings page. Settings stay env vars (one place, the same on every host, testable); invite links are listed under "Possible later work" in PLAN.md.
- **Deploy target.** Not chosen. Nothing here depends on a vendor: Docker, Compose, Caddy and the S3 API.
