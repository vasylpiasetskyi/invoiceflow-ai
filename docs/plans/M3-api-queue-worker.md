# M3 task plan: API, storage, queue, worker, Postman

Source of truth: `docs/PLAN.md`, section M3. This file only breaks M3 into tasks. It does not change scope.

**Done when (from PLAN.md):** the full upload, process, inspect flow works from Postman against `docker compose up` with local Qwen, and integration tests prove no double processing, retry then DLQ, idempotent re-upload, and tenant isolation.

M3 turns the M2 extractor into a service: an admin uploads a PDF over the JSON API, the file goes to S3-compatible storage, a job goes to a Postgres queue in the same transaction as the document row, and a worker extracts the invoice. Business checks (M4) and review routing (M5) are not part of M3: a processed document ends as `extracted` or `failed`, and the API shows `checks: null`.

## Decisions

1. **Tables.** `tenants`, `users` (email, role, tenant), `api_keys` (hash, prefix, user, revoked), `documents` (tenant, status, file hash, storage key, original file name for display only, size, pages), `extractions` (one row per processing run: invoice JSON, model, prompt id, attempts, tokens, cost, latency, error) and `jobs` (queue). Every tenant-owned table has `tenant_id`. UUID primary keys.
2. **API keys, hashed with SHA-256.** A key is 32 random bytes, shown once by `invoiceflow create-user`. Only its SHA-256 hash is stored, with a short prefix to recognise it in lists. A slow password hash (argon2) is for low-entropy passwords and comes with web sign-in in M6; for random keys a fast hash is enough. Bearer auth resolves the user and the tenant on every request; `viewer` keys are read-only.
3. **Repository layer with a required tenant.** `DocumentRepository(session, tenant_id)` and similar: no method exists without a tenant, so a query without `tenant_id` cannot be written by accident. A document of another tenant is a 404, never a 403, so IDs do not reveal what exists. The only cross-tenant query is the worker's job claim; the job carries its tenant id, and the worker reads the document through the repository with it.
4. **Upload order: storage, then one DB transaction.** Guards first (size read in chunks with a hard limit, `%PDF-` magic bytes, page count, readable). Then the SHA-256 of the file: if the tenant already has it, the existing document is returned (idempotent re-upload). Otherwise the file goes to storage under a random key (`documents/<tenant_id>/<uuid>`; the tenant prefix lets maintenance work one tenant at a time), then the document row and its job are inserted in one transaction. If the transaction fails (for example a concurrent upload of the same file hits the unique constraint), the object is deleted. A cleanup command removes objects that no row of their tenant points to and that are older than an hour, for the case where the process dies between the two steps.
5. **Postgres queue with SKIP LOCKED.** Claim: one `UPDATE ... WHERE id = (SELECT ... FOR UPDATE SKIP LOCKED LIMIT 1) RETURNING` that picks a due job (`queued`, or `running` with an expired lock), sets a new lock token and `locked_until = now() + visibility timeout`, and counts the attempt. Finishing a job checks the lock token (a fencing token): a worker whose lock expired and was taken over cannot overwrite the newer result. ADR 0001 records why Postgres and not Kafka.
6. **Retries.** Errors that can pass (LLM server down, timeout, rate limit, storage error) retry with exponential backoff and jitter, up to `JOB_MAX_ATTEMPTS`; then the job goes to `dead` and the document to `failed` with the last error. Errors that cannot pass (not a PDF, no text layer, an answer that is invalid after the extractor's own retry) fail the document at once without retries. The visibility timeout comes from config and must be longer than two LLM calls.
7. **Worker.** `invoiceflow worker`: the same image as the API, one job at a time per process, scaled by running more processes. It polls with a short sleep when the queue is empty. On SIGTERM it stops claiming, finishes the current job, and exits; Compose gives it a grace period longer than one job.
8. **Document status in M3:** `queued`, `processing`, `extracted`, `failed`. M4 and M5 add check results and routing on top.
9. **Downloads return a short-lived presigned URL as JSON** (`{"url": ..., "expires_in": 300}`), after the tenant check. JSON rather than a redirect, so Postman and scripts can see and test it.
10. **List and export.** `GET /documents` filters by status and created date, with keyset pagination (`limit`, `cursor`) that stays correct while new documents arrive. Export as JSON (with line items) or CSV (one row per document, header fields); CSV cells that start with `=`, `+`, `-` or `@` are prefixed so spreadsheets do not run them as formulas.
11. **Storage behind a small interface.** `Storage` with put, get, delete, list and presigned URL; an S3 implementation (tested against MinIO in a container) and an in-memory one for API tests.
12. **Postman and Newman in CI without an LLM.** The collection covers auth errors, upload, idempotent re-upload, list, detail, download URL, export and tenant isolation. CI runs it with Newman against Compose without a worker, so no model is needed and nothing waits on extraction. The full flow with processing (upload, wait for `extracted`, inspect) runs locally against Compose with Ollama.

## Tasks

Each task is one small commit. Tests ship with the code. Integration tests use a real Postgres in Docker; unit tests never call a real LLM.

### T1. Data model and migration
- SQLAlchemy models for decision 1, migration `0002`, constraints: unique `(tenant_id, file_sha256)` on documents, unique key hash, foreign keys with tenant ids, check constraints on status values.
- Tests: migration up and down on a real Postgres; constraints reject a duplicate file per tenant and allow the same file in two tenants.

### T2. Users, API keys, auth
- `invoiceflow create-user --email ... --role admin|viewer --tenant ...` (creates the tenant if missing, prints the key once); `invoiceflow` console script.
- Bearer auth dependency; role check for writes; revoked and unknown keys give 401 with no hint which part was wrong.
- Tests: key hashing, CLI, 401 and 403 cases.

### T3. Storage adapter
- `Storage` interface, S3 implementation over the existing client, in-memory implementation, random keys, presigned URLs.
- Tests: S3 implementation against MinIO in a container; in-memory behaves the same on the shared cases.

### T4. Upload
- `POST /documents` (multipart) with the guards and the order from decision 4; limits from env (`MAX_UPLOAD_BYTES`, `MAX_UPLOAD_PAGES`); 201 for a new document, 200 with the existing one for a re-upload.
- `invoiceflow cleanup-orphans`.
- Tests: each guard with its status code (413, 415, 422), idempotent re-upload, same file in two tenants, failed transaction leaves no object, concurrent upload of one file gives one document.

### T5. Read endpoints and export
- `GET /documents`, `GET /documents/{id}` (status, extraction, job attempts and last error, `checks: null`), `GET /documents/{id}/file`, `GET /documents/export?format=json|csv`.
- Tests: filters, pagination across pages while inserting, CSV formula guard, and tenant isolation by list, by ID, by download and by export.

### T6. Queue and worker
- Enqueue, claim, finish with fencing, retry with backoff, dead letter; the worker loop with graceful shutdown; `worker` service in Compose.
- Processing: read the file from storage, extract text, `extract_invoice`, store the extraction, set the status.
- ADR 0001: Postgres queue instead of Kafka.
- Tests (integration, fake LLM provider): two workers on one queue never process a job twice; a failing provider retries then goes to `dead`; an expired lock is taken over and the old worker's finish is rejected; a permanent error fails at once; SIGTERM finishes the current job.

### T7. Postman and Newman
- `postman/InvoiceFlow.postman_collection.json` and `postman/local.postman_environment.json` (base URL, admin and viewer keys of two tenants), with test scripts on key requests.
- CI job: Compose up without the worker, create users, run the collection with Newman.
- README: API section with the Postman steps and the local full-flow run.

### T8. Verification
- Full flow from Postman against `docker compose up` with local Qwen: upload a dataset invoice, see it `extracted`, inspect the fields, download the file.
- Tick the M3 boxes in PLAN.md.

## Verification before calling M3 done

- [ ] ruff, mypy, pytest green; CI green on the branch, including Newman; no test calls a real LLM.
- [ ] Integration tests prove: no double processing, retry then dead letter, idempotent re-upload, tenant isolation (list, by ID, download, export).
- [ ] Full upload, process, inspect flow works from Postman against Compose with local Qwen.
- [ ] No query on tenant data without `tenant_id`; no upload stored under a user-supplied name or on local disk.
- [ ] ADR 0001 committed.

## Open questions

1. **Status names.** `queued`, `processing`, `extracted`, `failed` for now; M5 adds review states. Fine to rename before T1 if another set reads better in the UI later.

## Risks and notes

- **Long LLM calls and the visibility timeout.** A 9B extraction can take two minutes and up to two calls; the timeout and the Compose grace period are set from that, and a lock expiry during a slow call is covered by the fencing token rather than assumed away.
- **Concurrency bugs hide in unit tests.** Claim, fencing and idempotency are tested on a real Postgres with real concurrent sessions, not mocks.
- **Scope.** If M3 runs long, the first cut is Newman in CI (the collection still ships and runs locally), as the scope priority in PLAN.md says.
