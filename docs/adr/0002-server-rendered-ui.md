# 0002. A server-rendered web UI, not a single-page app

Status: accepted

## Context

The web app is how most people will first see the project: an admin uploads and reviews invoices, a visitor opens the demo and looks at a sample invoice's fields and checks. Its pages are forms and tables: sign in, a filtered list, a detail page, an upload form, review actions. A few parts change without a reload: the status of a document being processed, the result of a correction.

The JSON API already exists and has every feature, with Bearer keys for Postman. The UI must not duplicate business rules, and must keep the deploy simple: one image for API and worker, no vendor services.

Options: a single-page app (React or similar) calling the JSON API, built with a Node toolchain and served as static files; or pages rendered by the same FastAPI app, with a small library for the dynamic parts.

## Decision

Server-rendered pages in the FastAPI app: Jinja2 templates, HTMX for the dynamic parts, Tailwind CSS for styling.

- **Same service layer.** Web routes call the functions the API routes call (upload, list, detail, correct, approve, reject, export) with the same `Principal`. Templates only display.
- **HTMX 2** for partial updates (status polling, review actions without a reload). It is one vendored, pinned file under `static/`, loaded from the app itself, not a CDN. The 2.x line is maintained and long stable; HTMX 4 (released in 2026) changes attribute inheritance, which the CSRF header setup relies on. Moving later is a small change.
- **Tailwind through its standalone CLI.** `scripts/build-css.sh` downloads a pinned release, checks its SHA-256, and builds `static/app.css`, which is committed. The image build and the tests need no download and no Node; CI rebuilds the CSS and fails if the committed file is out of date.
- **Strict Content-Security-Policy** on pages: scripts, styles and fonts from the app only; no inline scripts, inline styles or `eval`. The theme script and HTMX are files; HTMX is configured not to inject styles.
- **Light and dark theme** with a switch; the choice is kept in the browser, and the page follows the system setting until a choice is made.

## Consequences

- One language and one deploy: the same image serves the API, the pages and the static files. No second build pipeline, no CORS, no tokens in browser storage: the web app uses HttpOnly session cookies.
- Pages are plain HTML first: they work without JavaScript except where they update live, and browser tests are simple HTTP requests against rendered HTML.
- Rich client-side interaction (for example editing a long table of line items with instant validation) is harder than in a SPA. If the review screen needs that, an isolated component can be added for it alone; this ADR would then be revisited.
- The built CSS is a generated file in the repository; the CI check keeps it honest.
