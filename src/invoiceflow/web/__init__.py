"""The browser UI: server-rendered pages on the same service layer as the JSON API."""

from fastapi import Depends, FastAPI
from fastapi.staticfiles import StaticFiles

from invoiceflow.web import (
    app_pages,
    document_detail,
    documents,
    pages,
    review,
    sandbox,
    signin,
    upload,
)
from invoiceflow.web.auth import install_sign_in_redirect
from invoiceflow.web.budget import note_budget
from invoiceflow.web.errors import install_error_pages
from invoiceflow.web.rendering import STATIC_DIR
from invoiceflow.web.security import install_security_headers


def install_web(app: FastAPI) -> None:
    # Every page can show that processing is paused (the daily LLM spend cap).
    budget = [Depends(note_budget)]
    routers = (pages, signin, sandbox, app_pages, documents, document_detail, upload, review)
    for module in routers:
        app.include_router(module.router, dependencies=budget)
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
    install_error_pages(app)
    install_sign_in_redirect(app)
    install_security_headers(app)


__all__ = ["install_web"]
