"""
Application factory. Everything a route needs is built here and kept on `app.state`, so tests can inject fakes:
`create_app(settings, sessionmaker=..., registry=..., glossary_applier=...)`.

app.state: settings, sessionmaker (None when no database), registry, glossary_applier and
provider_limiters (dict: provider name -> asyncio.Semaphore).
"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy.exc import InterfaceError, OperationalError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from translation_service import __version__
from translation_service.api import compare, detect, glossary, health, requests, translate, transliterate_translate
from translation_service.config import Settings, load_settings
from translation_service.db.session import create_engine, create_sessionmaker
from translation_service.errors import ERROR_BAD_REQUEST, ERROR_SERVICE
from translation_service.glossary import GlossaryApplier, build_applier
from translation_service.limits import RequestLimitsMiddleware
from translation_service.log import configure_logging, get_logger
from translation_service.openapi import install as install_openapi
from translation_service.providers.registry import ProviderRegistry, build_registry
from translation_service.tracing import RequestContextMiddleware


def create_app(
    settings: Settings | None = None,
    *,
    sessionmaker: async_sessionmaker[AsyncSession] | None = None,
    registry: ProviderRegistry | None = None,
    glossary_applier: GlossaryApplier | None = None,
) -> FastAPI:
    settings = settings if settings is not None else load_settings()
    configure_logging(settings)

    engine = None
    if sessionmaker is None:
        engine = create_engine(settings)
        sessionmaker = create_sessionmaker(engine)
    registry = registry if registry is not None else build_registry(settings)
    applier = glossary_applier if glossary_applier is not None else build_applier(settings, sessionmaker)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        yield
        try:
            await registry.aclose()
        finally:                      # a provider that fails to close must not leave the database pool open
            if engine is not None:
                await engine.dispose()

    docs_on = settings.ENV != "prod"          # /docs, /redoc and /openapi.json are open (no auth): keep them out of production
    app = FastAPI(title="translation-service", version=__version__, lifespan=lifespan,
                  docs_url="/docs" if docs_on else None, redoc_url="/redoc" if docs_on else None,
                  openapi_url="/openapi.json" if docs_on else None)
    app.state.settings = settings
    app.state.sessionmaker = sessionmaker
    app.state.registry = registry
    app.state.glossary_applier = applier
    # one limit per provider for the whole service (not per request): MAX_CONCURRENT_PROVIDER_CALLS calls at a time to each, so a slow
    # or failing provider cannot hold the slots a healthy one needs
    app.state.provider_limiters = {name: asyncio.Semaphore(settings.MAX_CONCURRENT_PROVIDER_CALLS) for name in registry.names}

    @app.exception_handler(OperationalError)
    @app.exception_handler(InterfaceError)
    @app.exception_handler(ConnectionError)
    @app.exception_handler(TimeoutError)
    async def database_unavailable(request: Request, exc: Exception) -> JSONResponse:
        """A database that cannot be reached is a 503 the caller can retry, not a 500; the class goes to the log, never the message.
        (Other database errors are bugs or bad input that validation should have caught: they stay a 500.)"""
        get_logger(__name__).error("database_unavailable", error_class=type(exc).__name__)
        summary = getattr(request.state, "summary", None)
        if summary is not None:
            summary.error_kind = ERROR_SERVICE
        return JSONResponse(status_code=503, content={"detail": "Database unavailable."})

    @app.exception_handler(RequestValidationError)
    async def invalid_request(request: Request, exc: RequestValidationError) -> JSONResponse:
        """422 with the problems only: no `input` (it would echo up to MAX_REQUEST_BYTES of the caller's text back, and a lone surrogate
        in it makes the response impossible to encode) and no `ctx`. Every part is made safe to encode."""
        def safe(value: object) -> str:
            return str(value).encode("utf-8", "backslashreplace").decode("utf-8")

        problems = [{"loc": [item if isinstance(item, int) else safe(item) for item in error.get("loc", ())],
                     "msg": safe(error.get("msg", "")), "type": safe(error.get("type", ""))} for error in exc.errors()]
        summary = getattr(request.state, "summary", None)
        if summary is not None:
            summary.error_kind = ERROR_BAD_REQUEST
        return JSONResponse(status_code=422, content={"detail": problems})

    # last added = outermost: the request context wraps everything, so limits answers (413, 429) also carry a request id
    app.add_middleware(RequestLimitsMiddleware, max_bytes=settings.MAX_REQUEST_BYTES,
                       rate_limit_per_minute=settings.RATE_LIMIT_PER_MINUTE)
    app.add_middleware(RequestContextMiddleware)

    for module in (health, translate, transliterate_translate, detect, compare, glossary, requests):
        app.include_router(module.router)
    install_openapi(app)
    return app
