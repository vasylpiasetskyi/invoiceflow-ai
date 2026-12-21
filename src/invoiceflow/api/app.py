"""FastAPI app factory.

Run with: uvicorn invoiceflow.api.app:create_app --factory
"""

from collections.abc import AsyncIterator, Sequence
from contextlib import AsyncExitStack, asynccontextmanager

import httpx
from fastapi import FastAPI
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

from invoiceflow.api.routes import documents, health, me, review
from invoiceflow.db.session import create_engine, create_sessionmaker
from invoiceflow.health.probes import DatabaseProbe, LLMProbe, Probe, StorageProbe
from invoiceflow.logs import configure_logging
from invoiceflow.settings import Settings, get_settings
from invoiceflow.storage.base import Storage
from invoiceflow.storage.s3 import S3Storage, create_s3_client
from invoiceflow.web import install_web


def create_app(
    settings: Settings | None = None,
    *,
    probes: Sequence[Probe] | None = None,
    storage: Storage | None = None,
) -> FastAPI:
    """Build the app.

    Tests pass `probes` to replace the real DB, storage and LLM checks (and then set
    `app.state.sessionmaker` themselves), and `storage` to replace S3.
    """
    settings = settings or get_settings()
    configure_logging(settings.log_level)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        app.state.settings = settings
        app.state.readiness_timeout_seconds = settings.readiness_timeout_seconds
        async with AsyncExitStack() as stack:
            if storage is None:
                s3_storage = S3Storage.from_settings(settings)
                stack.callback(s3_storage.close)
                app.state.storage = s3_storage
            else:
                app.state.storage = storage

            if probes is not None:
                app.state.probes = list(probes)
                yield
                return

            timeout = settings.readiness_timeout_seconds
            engine = create_engine(settings)
            stack.push_async_callback(engine.dispose)
            app.state.sessionmaker = create_sessionmaker(engine)
            http = await stack.enter_async_context(httpx.AsyncClient(timeout=timeout))
            # One attempt and a short timeout: readiness should answer fast, not retry.
            s3 = create_s3_client(settings, timeout_seconds=timeout, max_attempts=1)
            stack.callback(s3.close)
            api_key = settings.llm_api_key.get_secret_value() if settings.llm_api_key else None

            app.state.probes = [
                DatabaseProbe(engine),
                StorageProbe(s3, settings.s3_bucket),
                LLMProbe(http, settings.llm_base_url, settings.llm_model, api_key),
            ]
            yield

    app = FastAPI(
        title="InvoiceFlow AI",
        summary="Invoice extraction, checks and human review (portfolio project, in progress).",
        version="0.1.0",
        lifespan=lifespan,
    )
    app.include_router(health.router)
    app.include_router(me.router)
    app.include_router(documents.router)
    app.include_router(review.router)
    install_web(app)
    # Outermost, so every part of the app sees the visitor's address, not the proxy's.
    # The app does this itself (the image runs uvicorn with --no-proxy-headers), so it
    # works the same under any server and in tests.
    app.add_middleware(ProxyHeadersMiddleware, trusted_hosts=settings.forwarded_allow_ips)
    return app
