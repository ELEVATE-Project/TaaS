"""Helpers of the logging, tracing, limits, health and request log tests."""
from __future__ import annotations

import asyncio
import io
import json
import logging
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import httpx
from fastapi import FastAPI, HTTPException, Request
from sqlalchemy.exc import OperationalError

from tests.conftest import make_settings
from translation_service.config import Settings
from translation_service.limits import FixedWindowRateLimiter, RequestLimitsMiddleware, enforce_rate_limit
from translation_service.log import HANDLER_MARK, configure_logging
from translation_service.tracing import RequestContextMiddleware, RequestSummary, summary_of

SERVICE_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")
MARKER_TEXT = "ZZ-MARKER-ಗೌಪ್ಯ-text"


class LogCapture:
    """The output of our logging handler, parsed. Call `configure_logging(settings)` through `capture_logs`."""

    def __init__(self, stream: io.StringIO) -> None:
        self.stream = stream

    def raw(self) -> str:
        return self.stream.getvalue()

    def lines(self) -> list[dict[str, Any]]:
        return [json.loads(line) for line in self.raw().splitlines() if len(line.strip()) > 0]

    def events(self, name: str) -> list[dict[str, Any]]:
        return [line for line in self.lines() if line.get("event") == name]


def capture_logs(settings: Settings | None = None, **overrides: Any) -> LogCapture:
    """Configure logging and send our handler's output to a string instead of stdout."""
    configure_logging(settings if settings is not None else make_settings(**overrides))
    stream = io.StringIO()
    handlers = [h for h in logging.getLogger().handlers if getattr(h, HANDLER_MARK, False)]
    assert len(handlers) == 1
    handlers[0].setStream(stream)
    return LogCapture(stream)


@dataclass
class FakeRegistry:
    names: tuple[str, ...] = ("bhashini",)

    async def aclose(self) -> None:
        return None


class FakeSession:
    def __init__(self, error: BaseException | None, delay: float = 0.0) -> None:
        self.error = error
        self.delay = delay

    async def __aenter__(self) -> FakeSession:
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        return None

    async def execute(self, statement: Any) -> None:
        if self.delay > 0:
            await asyncio.sleep(self.delay)
        if self.error is not None:
            raise self.error


@dataclass
class FakeSessionmaker:
    """Stands in for the async sessionmaker: `async with sm() as session`, and `session.execute` raises `error` when it is set."""
    error: BaseException | None = None
    delay: float = 0.0
    calls: list[str] = field(default_factory=list)

    def __call__(self) -> FakeSession:
        self.calls.append("session")
        return FakeSession(self.error, self.delay)


def database_down_error() -> OperationalError:
    """An error whose text looks like a leaked connection string: no response may ever contain it."""
    return OperationalError("SELECT 1", {}, Exception("connection to postgresql://user:hunter2@db.internal:5432/prod refused"))


def build_test_app(
    settings: Settings | None = None, *, sessionmaker: Any = None, max_bytes: int = 1_000_000, rate_limit: int = 0,
    clock: Callable[[], float] | None = None,
) -> FastAPI:
    """A small app with the two middlewares in the same order as main.py and a few routes that exercise them."""
    app = FastAPI()
    app.state.settings = settings if settings is not None else make_settings()
    app.state.sessionmaker = sessionmaker
    app.state.registry = FakeRegistry()
    limit_args: dict[str, Any] = {"max_bytes": max_bytes, "rate_limit_per_minute": rate_limit}
    if clock is not None:
        limit_args["clock"] = clock
    app.state.rate_limiter = FixedWindowRateLimiter(rate_limit, **({} if clock is None else {"clock": clock}))
    app.add_middleware(RequestLimitsMiddleware, **limit_args)
    app.add_middleware(RequestContextMiddleware)

    @app.get("/ping")
    async def ping() -> dict[str, str]:
        return {"ok": "yes"}

    @app.get("/items/{item_id}")
    async def item(item_id: str, request: Request) -> dict[str, str]:
        return {"request_id": request.state.request_id}

    @app.post("/echo")
    async def echo(request: Request) -> dict[str, int]:
        return {"bytes": len(await request.body())}

    @app.get("/work")
    async def work(request: Request) -> dict[str, str]:
        summary = summary_of(request)
        summary.provider = "bhashini"
        summary.model = "m1"
        summary.source_language = "kn"
        summary.target_language = "en"
        summary.items = 3
        summary.chars = 42
        summary.failed_items = 1
        summary.error_kind = "service"
        summary.tenant_id = "tenant-a"
        summary.service_id = "00000000-0000-0000-0000-000000000001"
        return {"ok": "yes"}

    @app.get("/body-trace")
    async def body_trace(request: Request) -> dict[str, str]:
        summary_of(request).caller_trace_id = "from-the-body"
        return {"ok": "yes"}

    @app.get("/authed")
    async def authed(request: Request) -> dict[str, str]:
        """Stands in for a route behind get_auth_context: the service is named by a header, and the limit is applied as auth does."""
        enforce_rate_limit(request, uuid.UUID(request.headers["X-Service"]))
        return {"ok": "yes"}

    @app.get("/boom")
    async def boom() -> None:
        raise RuntimeError(f"cannot process {MARKER_TEXT}")

    @app.get("/unavailable")
    async def unavailable() -> None:
        raise HTTPException(status_code=502, detail="provider down")

    return app


def client_for(app: FastAPI) -> httpx.AsyncClient:
    """An in-process client that returns the 500 response instead of re-raising what the app raised."""
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    return httpx.AsyncClient(transport=transport, base_url="http://testserver")


class FakeClock:
    def __init__(self, now: float = 1000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def finished_summary(**overrides: Any) -> RequestSummary:
    """A summary as a route leaves it after a call that found a tenant and a calling service."""
    values: dict[str, Any] = dict(
        endpoint="POST /v1/translate", provider="bhashini", model="m1", source_language="kn", target_language="en", items=3, chars=42,
        failed_items=1, error_kind="service", caller_trace_id="wf-1", tenant_id="tenant-a", service_id=str(SERVICE_ID))
    values.update(overrides)
    return RequestSummary(**values)
