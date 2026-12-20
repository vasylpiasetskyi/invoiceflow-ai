"""Security headers for the web pages."""

from collections.abc import Awaitable, Callable

from fastapi import FastAPI, Request, Response

# No inline scripts or styles anywhere: theme.js and HTMX are files, and HTMX is told not to
# add its own <style> (see the htmx-config meta tag in base.html).
CONTENT_SECURITY_POLICY = "; ".join(
    (
        "default-src 'self'",
        "script-src 'self'",
        "style-src 'self'",
        "img-src 'self' data:",
        "font-src 'self'",
        "connect-src 'self'",
        "object-src 'none'",
        "frame-src 'none'",
        "base-uri 'none'",
        "form-action 'self'",
        "frame-ancestors 'none'",
    )
)

PAGE_HEADERS = {
    "Content-Security-Policy": CONTENT_SECURITY_POLICY,
    "Referrer-Policy": "same-origin",
    "X-Frame-Options": "DENY",
    "Cross-Origin-Opener-Policy": "same-origin",
}

# The interactive API docs load their scripts from a CDN; they keep FastAPI's defaults.
_DOCS = ("/docs", "/redoc")
# Pages with a user's data or a sign-in form: never stored, so the back button on a shared
# computer cannot show them after sign-out.
_PRIVATE = ("/app", "/login")


def install_security_headers(app: FastAPI) -> None:
    @app.middleware("http")
    async def security_headers(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        is_page = response.headers.get("content-type", "").startswith("text/html")
        if is_page and not request.url.path.startswith(_DOCS):
            response.headers.update(PAGE_HEADERS)
        if request.url.path.startswith(_PRIVATE):
            response.headers["Cache-Control"] = "no-store"
        return response
