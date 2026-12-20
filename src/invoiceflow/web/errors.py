"""Designed error pages for browsers; the JSON API keeps its JSON errors."""

from http import HTTPStatus

from fastapi import FastAPI, Request
from fastapi.exception_handlers import http_exception_handler
from fastapi.responses import PlainTextResponse, Response
from starlette.exceptions import HTTPException as StarletteHTTPException

from invoiceflow.web.rendering import render

# Paths of the JSON API and its docs. Errors there are always JSON, whatever the client accepts.
API_PREFIXES = ("/documents", "/review", "/me", "/health", "/ready", "/docs", "/redoc")
API_FILES = ("/openapi.json",)

_PAGES = {
    403: ("Not allowed", "Your account cannot do this. Ask an admin if you need it."),
    404: ("Page not found", "This page does not exist, or it belongs to another account."),
    500: ("Something broke", "The server could not finish this request. Try again in a minute."),
}


def is_api_path(path: str) -> bool:
    return path in API_FILES or any(
        path == prefix or path.startswith(prefix + "/") for prefix in API_PREFIXES
    )


def wants_page(request: Request) -> bool:
    """A browser asking for a page (or HTMX for a piece of one), not an API client."""
    if is_api_path(request.url.path):
        return False
    return "text/html" in request.headers.get("accept", "") or "hx-request" in request.headers


def error_page(request: Request, status: int, detail: str | None = None) -> Response:
    """The designed page for a status. A detail written for people replaces the default
    message; Starlette's own phrases ("Not Found") do not."""
    title, message = _PAGES.get(status, ("Request failed", "The request could not be completed."))
    if detail and detail != HTTPStatus(status).phrase:
        message = detail
    return render(
        request, "error.html", {"status": status, "title": title, "message": message}, status=status
    )


def install_error_pages(app: FastAPI) -> None:
    @app.exception_handler(StarletteHTTPException)
    async def http_error(request: Request, exc: StarletteHTTPException) -> Response:
        if wants_page(request):
            detail = exc.detail if isinstance(exc.detail, str) else None
            response = error_page(request, exc.status_code, detail)
            if exc.headers:
                response.headers.update(exc.headers)
            return response
        return await http_exception_handler(request, exc)

    @app.exception_handler(Exception)
    async def server_error(request: Request, exc: Exception) -> Response:
        # Starlette logs the exception and re-raises it after this response is sent.
        if wants_page(request):
            return error_page(request, 500)
        return PlainTextResponse("Internal Server Error", status_code=500)
