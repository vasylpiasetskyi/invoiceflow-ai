# M6 task plan: web app

Source of truth: `docs/PLAN.md`, section M6. This file only breaks M6 into tasks. It does not change scope.

**Done when (from PLAN.md):** a visitor goes from landing page to a sample invoice's extracted data and checks in under a minute, and an admin can upload and review in the browser.

M6 puts a browser UI on top of the same service layer the JSON API uses. Admins sign in with a password, upload invoices, follow their status, and review the ones that need a person. Visitors press "View demo" and get a read-only session on a seeded demo tenant. The API, its Bearer keys and the Postman collection stay as they are.

## Decisions

1. **Server-rendered pages: Jinja2 + HTMX + Tailwind**, recorded in `docs/adr/0002-server-rendered-ui.md`. One language, one deploy, one image; the pages are forms and tables. HTMX is vendored as one pinned file under `static/` (no CDN). Tailwind runs as the standalone CLI (no Node toolchain): `scripts/build-css.sh` downloads a pinned version, checks its SHA-256, and builds `src/invoiceflow/web/static/app.css`. The built CSS is committed, so the image build and tests need no download; CI rebuilds it and fails if it differs.
2. **Same service layer.** Web routes call the functions the API calls (`upload_document`, `correct_document`, `approve_document`, `reject_document`, `load_detail`, `collect_rows`) with the same `Principal`. No business rule lives in a template or a web route. The web package is `src/invoiceflow/web/` (routes, templates, static).
3. **URLs.** The API keeps its paths. Pages: `/` (landing), `/login`, `/logout`, `/demo`, and `/app/...` for signed-in pages: `/app/documents`, `/app/documents/{id}`, `/app/upload`, `/app/review`, `/app/export`. HTMX partials live under the same paths and answer with a fragment when the `HX-Request` header is set.
4. **Passwords and sessions.**
   - `users.password_hash` (nullable: API-only users have none), argon2id via `argon2-cffi`. A new command `invoiceflow set-password --email ...` asks for the password twice (or reads it from stdin with `--stdin`); no password is ever printed or logged. `create-user` is unchanged.
   - Sessions in Postgres: `web_sessions` (SHA-256 of a random token, tenant, user, CSRF token, created, last seen, expires). The cookie holds the token only: `HttpOnly`, `SameSite=Lax`, `Path=/`, `Secure` from `SESSION_COOKIE_SECURE` (true by default; false in `.env.example` for plain-HTTP local use). Lifetime from `SESSION_MAX_AGE_HOURS`. Logout deletes the row. Sign-in creates a new session, so a token from before sign-in is never reused.
   - `Principal` gets an optional `api_key_id` and an optional `session_id`, so the same type serves both ways in.
5. **CSRF.** Every unsafe request to a signed-in page needs the session's CSRF token: a hidden form field, or the `X-CSRF-Token` header that HTMX sends from `hx-headers` on `<body>`. Requests without a session (login, "View demo") check that `Origin` (or `Referer`) matches the request's host. A failed check is `403` with an error page. The JSON API is not affected: it uses Bearer keys, not cookies.
6. **Login rate limit.** Failed sign-ins are recorded in `login_attempts` (email, client IP, time). After `LOGIN_MAX_FAILURES_PER_EMAIL` failures for one email, or `LOGIN_MAX_FAILURES_PER_IP` from one IP, within `LOGIN_WINDOW_MINUTES`, sign-in is refused with `429` and the same message whatever the reason. The wrong-email and wrong-password answers are identical, and a wrong email still runs one argon2 verify, so timing does not tell them apart. Old rows are deleted as new ones are written. Behind a proxy the client IP comes from the proxy headers; that setup is M7.
7. **Demo tenant and "View demo".**
   - `invoiceflow seed-demo [--reset]` creates the tenant `demo` with a viewer user `visitor@demo.invalid` (no password, no API key), imports the dataset's suppliers and purchase orders, and loads all 150 invoices of dataset v1 in dataset order. `--reset` deletes the tenant's documents, extractions, audit events and stored files first; without it, a seeded tenant is left alone.
   - Each invoice is uploaded through `upload_document` (S3, document row, audit event), and its extraction is the **recorded answer** of qwen3.5:9b from `evals/runs/v1-qwen3.5-9b.jsonl`, with that run's tokens and latency. The checks and routing run with the worker's functions and the report's reference date. So the demo shows the same model output and the same check results as the committed report, costs nothing, needs no GPU, and gives the same result every time. See open question 1.
   - **New suppliers.** The app sends a supplier's invoices to review until a person approves one of them; nobody approves in a fresh demo. So the seed acts as a reviewer in one case only: the first invoice of a supplier whose only reason for review is "new supplier" (every check passed) is approved by a seed user, `seed@demo.invalid`, with a comment saying so in the audit log. Everything else follows the app's own rule. The report instead counts a supplier as known after its first invoice, approved or not, so the demo's counts differ from the report's: on dataset v1, 95 auto-approved, 12 approved by the seed and 43 in review, against the report's 102 auto-approved and 48 in review. The demo does not claim the report's routing numbers.
   - The image includes `evals/dataset/v1/` (documents, suppliers, purchase orders) and that one run file; `DEMO_DATA_DIR` says where (set in the image, never hardcoded in code).
   - `POST /demo` creates a session for the visitor user and redirects to the document list. The visitor is a `viewer`: no upload link, no review buttons, and the server refuses those actions with `403` whatever the page shows. A banner says the data is synthetic, the extractions are recorded from the eval run, and the first invoice of each supplier was approved by the seed.
8. **Pages.**
   - **Landing:** what it does in one sentence, the measured numbers from the committed report (with a link to it), "View demo" and "Sign in".
   - **Document list:** status, file name, supplier, invoice number, total, uploaded time; filters for status and dates (the API's filters); keyset pages. Rows still `queued` or `processing` poll their own fragment every few seconds with HTMX and stop when done.
   - **Document detail:** the PDF next to the extracted fields; check results with reasons; routing reasons; corrections (old and new value); the audit trail. The PDF is shown from a short-lived presigned URL after the tenant check, as for downloads, with an "Open PDF" link as a fallback.
   - **Upload (admin):** several files at once, by file picker or drag and drop, each sent through `upload_document`; a result per file (new, already uploaded, refused with the reason). The size, page and type guards are the API's.
   - **Review (admin):** the queue (oldest first, with reasons); on the detail page, a form to correct header fields, then approve (optional comment) or reject (reason required). A `409` from a concurrent decision is shown as a message, not an error page.
   - **Export:** CSV and JSON with the list's current filters, through `collect_rows`.
   - **States:** empty list, no results for a filter, processing, failed (with the error), the 404, 403 and 500 pages, all designed. Responsive from phone width up.
   - **Light and dark theme.** A switch in the top bar on every page, the landing and sign-in pages included. The first visit follows the system setting (`prefers-color-scheme`); a choice made with the switch is kept in the browser (`localStorage`), not on the server, so it works for visitors too. Tailwind's `dark:` variant with a class on `<html>`. A small static script in `<head>` sets the class before the page paints, so a dark page never flashes white; it is a file, not an inline script, so the CSP stays strict. Both themes meet WCAG AA contrast, status colours included.
9. **Security headers on pages:** a Content-Security-Policy (`default-src 'self'`; `frame-src` and `object-src` allow the storage public endpoint for the PDF preview; no inline scripts), `X-Content-Type-Options: nosniff`, `Referrer-Policy: same-origin`, `frame-ancestors 'none'`. Every page repeats the API's tenant rule: another tenant's document is `404`.

## Tasks

Each task is one small commit. Tests ship with the code. Integration tests use a real Postgres in Docker and the in-memory storage; unit tests never call a real LLM.

### T1. Web skeleton and ADR 0002
- `docs/adr/0002-server-rendered-ui.md`.
- `src/invoiceflow/web/`: Jinja2 setup, base layout, static files, the landing page, the 403/404/500 pages, security headers. Vendored HTMX; `scripts/build-css.sh` and the committed `app.css`; the CI check that the CSS is up to date.
- The theme switch and both colour themes in the base layout.
- Tests: the landing page renders with its numbers and links; unknown page is the designed 404; headers are set; every page loads the theme script and has the switch.

### T2. Passwords, sessions, CSRF and login rate limit
- Migration: `users.password_hash`, `web_sessions`, `login_attempts`. `invoiceflow set-password`. Settings with `.env.example` entries.
- `/login`, `/logout`; a session dependency that yields a `Principal`; admin-only pages; the CSRF check; the rate limit.
- Integration tests: sign in and out; a wrong email and a wrong password look the same; the limit refuses the next attempt by email and by IP; an expired or deleted session redirects to sign-in; a form without the CSRF token, or a cross-origin login, is `403`; a cookie has the flags above; a user without a password cannot sign in.

### T3. Demo seed and "View demo"
- `invoiceflow seed-demo [--reset]` as in decision 7; the image gets the demo data and `DEMO_DATA_DIR`.
- `POST /demo` and the demo banner.
- Integration tests: seeding gives 150 documents with the recorded extractions and the routes described in decision 7; a second seed without `--reset` changes nothing; `--reset` restores the seeded state after a document was approved; another tenant's data is untouched; "View demo" gives a viewer session on the demo tenant.

### T4. Document list and export
- The list page with filters, pages, live status polling, and the export links.
- Integration tests: only the tenant's documents; filters and pages match the API; a polling fragment for a finished document stops polling; export returns the same rows as the API's export.

### T5. Document detail
- PDF preview, extracted fields and line items, checks, routing reasons, corrections, audit trail.
- Integration tests: every section renders for an auto-approved, a reviewed and a failed document; another tenant's document is `404`; the PDF link is a presigned URL for this document's key only.

### T6. Upload page
- Several files by picker or drag and drop; a result per file.
- Integration tests: an admin uploads two files and gets two documents and jobs; a duplicate shows the existing document; a non-PDF and a file over the size limit are refused with the reason; a viewer gets `403`.

### T7. Review in the browser
- Review queue page; correct header fields; approve; reject.
- Integration tests: a correction re-runs the checks and shows the result; approve and reject change the status and the audit trail; a viewer gets `403`; a decision on a document that is no longer in review shows the `409` message; the CSRF token is required on every action.

### T8. Docs and verification
- README: the web app in the status line and "What it does", screenshots, how to set a password and seed the demo, the new settings.
- Check in a browser, at phone and desktop widths and in both themes: landing -> "View demo" -> a sample invoice's fields and checks, timed; sign in as admin, upload, follow the status, correct, approve.
- Tick the M6 boxes in PLAN.md.

## Verification before calling M6 done

- [ ] ruff, mypy, pytest green; CI green on the branch, including Newman and the CSS check; no test calls a real LLM.
- [x] Integration tests prove: sessions, CSRF and the login rate limit work as described; a viewer cannot upload or review; no page shows or acts on another tenant's documents.
- [x] `seed-demo --reset` restores the demo, with the recorded extractions and the routes described in decision 7.
- [x] Landing page to a sample invoice's fields and checks in under a minute, checked in a browser: two clicks ("View demo", then an invoice).
- [x] An admin uploads and reviews in the browser.

## Open questions

1. **Demo extractions: recorded or live.** Recorded answers from the committed qwen3.5:9b run (decision 7) make the demo free, fast, reproducible and runnable without a GPU, and match the report exactly. The alternative is to queue the 150 invoices for the worker, which needs a running LLM at seed time and gives slightly different results each time. An option `--live` that queues them for the worker instead is cheap to add.
2. **All 150 invoices or a curated subset.** All 150 make the demo's auto-approved share and review queue the same as in the report; a smaller set loads faster but needs its own numbers. The list has filters and pages, so 150 rows stay easy to browse.
3. **Corrections in the browser.** The API corrects header fields and line items. The browser form covers header fields first; line items in the form are the first cut if M6 runs long (they stay correctable through the API).

## Risks and notes

- **PDF preview across origins.** The preview loads the PDF from the storage endpoint, not from the app. If a browser or the storage service refuses to show it in a frame, the fallback is the "Open PDF" link; serving the file through the app is the alternative, at the cost of the API's presigned-URL design.
- **Look.** It is what a client sees first: one layout, one type scale, a small palette, clear status colours, checked at phone and desktop widths and with keyboard only.
- **Visitor sessions** are rows in `web_sessions` like any other, and expire the same way. Limits on how many a single IP can create belong to the demo guards in M7.
- **Proxy headers and HTTPS** (client IP for the rate limit, `Secure` cookies) are set up with Caddy in M7.
