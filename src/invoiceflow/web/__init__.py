"""The browser UI: server-rendered pages on the same service layer as the JSON API."""

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from invoiceflow.web import (
    app_pages,
    document_detail,
    documents,
    pages,
    review,
    signin,
    upload,
)
from invoiceflow.web.auth import install_sign_in_redirect
from invoiceflow.web.errors import install_error_pages
from invoiceflow.web.rendering import STATIC_DIR
from invoiceflow.web.security import install_security_headers


def install_web(app: FastAPI) -> None:
    app.include_router(pages.router)
    app.include_router(signin.router)
    app.include_router(app_pages.router)
    app.include_router(documents.router)
    app.include_router(document_detail.router)
    app.include_router(upload.router)
    app.include_router(review.router)
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
    install_error_pages(app)
    install_sign_in_redirect(app)
    install_security_headers(app)


__all__ = ["install_web"]
