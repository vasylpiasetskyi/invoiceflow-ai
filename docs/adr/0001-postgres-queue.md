# 0001. A job queue in Postgres, not a message broker

Status: accepted

## Context

Every uploaded invoice needs background work: read the PDF, call the LLM (seconds to a few minutes), store the result. The expected volume is hundreds to a few thousand documents a day. The work must survive restarts, retry errors that can pass, stop retrying the ones that cannot, and never process one document twice at the same time.

Options: a broker (Kafka, RabbitMQ) or a task framework on Redis (Celery, RQ), or a `jobs` table in the Postgres database the app already uses.

## Decision

A `jobs` table in Postgres.

- **Enqueue in the same transaction as the document row.** An upload either creates both the document and its job, or neither. A broker would need a transactional outbox to get the same guarantee.
- **Claim with `FOR UPDATE SKIP LOCKED`** in one `UPDATE ... RETURNING`: concurrent workers take different jobs and never wait for each other. The claim sets a lock with a visibility timeout and a new `lock_token`.
- **Fencing token.** Finishing, retrying or burying a job checks the `lock_token`. A worker whose lock expired and was taken over cannot overwrite the newer result.
- **Retries** with exponential backoff and jitter (`run_after`), up to `max_attempts`; then the job is `dead` and the document `failed`, with the last error kept. Errors that cannot pass fail at once.
- **Times from the database clock** (`now()`), so workers on different hosts agree.

## Consequences

- One service fewer to run, back up and secure: the demo and any VPS need Postgres and S3-compatible storage only.
- Job state can be read with SQL, next to the documents it belongs to.
- Workers poll (a short sleep when idle) instead of being pushed jobs. At this volume the cost is a cheap indexed query per worker per second; `LISTEN/NOTIFY` could remove it if latency mattered.
- The limit is write load on one database. Many thousands of jobs a second, or several consumers per event, would call for a broker; this ADR would then be revisited.
- At-least-once processing: a worker that dies after the LLM call but before it stores the result causes one repeated LLM call after the lock expires. The fencing token keeps a second result from overwriting the first.
