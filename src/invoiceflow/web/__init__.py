"""The browser UI: server-rendered pages on the same service layer as the JSON API."""

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from invoiceflow.web import pages
from invoiceflow.web.errors import install_error_pages
from invoiceflow.web.rendering import STATIC_DIR
from invoiceflow.web.security import install_security_headers


def install_web(app: FastAPI) -> None:
    app.include_router(pages.router)
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
    install_error_pages(app)
    install_security_headers(app)


__all__ = ["install_web"]
