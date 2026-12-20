"""Security headers for the web pages."""

from collections.abc import Awaitable, Callable

from fastapi import FastAPI, Request, Response


# No inline scripts or styles anywhere: theme.js and HTMX are files, and HTMX is told not to
# add its own <style> (see the htmx-config meta tag in base.html).
def content_security_policy(*, frame_src: str | None = None) -> str:
    """The pages' policy. `frame_src` is the one origin a page may frame: the storage
    host of the PDF it shows; every other page frames nothing."""
    return "; ".join(
        (
            "default-src 'self'",
            "script-src 'self'",
            "style-src 'self'",
            "img-src 'self' data:",
            "font-src 'self'",
            "connect-src 'self'",
            "object-src 'none'",
            f"frame-src {frame_src}" if frame_src else "frame-src 'none'",
            "base-uri 'none'",
            "form-action 'self'",
            "frame-ancestors 'none'",
        )
    )


CONTENT_SECURITY_POLICY = content_security_policy()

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
            for name, value in PAGE_HEADERS.items():
                response.headers.setdefault(name, value)  # a page may set its own CSP
        if request.url.path.startswith(_PRIVATE):
            response.headers["Cache-Control"] = "no-store"
        return response
