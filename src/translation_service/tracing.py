"""
Request id, caller trace id and the per-request summary.

The contract that the routes use:
- `request.state.request_id`  'req_<ulid>', also sent as the X-Request-ID response header (always our own id, never the caller's);
- `request.state.summary`     a mutable RequestSummary the routes fill (handlers call `summary_of(request)`).

`RequestContextMiddleware` is the outermost layer. It gives every request an id, binds the id (and the caller's trace id) to every log
line of the request, writes ONE summary line at the end and, when REQUEST_LOG_DB is on, the request_log row. It is a pure ASGI
middleware (not BaseHTTPMiddleware) for two reasons: the context variables bound here stay visible to the routes' own log lines, and
the response is never buffered.
"""
from __future__ import annotations

import asyncio
import time
import traceback
from dataclasses import dataclass
from typing import Any

import structlog
from fastapi import Request
from starlette.datastructures import Headers, MutableHeaders
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send
from ulid import ULID

from translation_service.log import get_logger
from translation_service.request_log import record_request

REQUEST_ID_HEADER = "X-Request-ID"
TRACEPARENT_HEADER = "traceparent"
MAX_HEADER_TRACE_CHARS = 200
INTERNAL_ERROR_DETAIL = "Internal server error."
CLIENT_CLOSED_REQUEST = 499
REQUEST_LOG_WRITE_TIMEOUT_SECONDS = 2.0     # a slow database must not hold the worker after the response is sent

log = get_logger("translation_service.request")


def new_request_id() -> str:
    return "req_" + str(ULID())


@dataclass
class RequestSummary:
    """What is logged and stored (never text). Routes set these fields; the middleware reads them at the end of the request."""
    endpoint: str = ""
    provider: str | None = None
    model: str | None = None
    source_language: str | None = None
    target_language: str | None = None
    items: int = 0
    chars: int = 0
    failed_items: int = 0
    error_kind: str | None = None
    caller_trace_id: str | None = None
    tenant_id: str | None = None
    service_id: str | None = None


def summary_of(request: Request) -> RequestSummary:
    return request.state.summary


def valid_trace_value(value: str | None) -> str | None:
    """The value when it is 1 to 200 printable ASCII characters and not blank, else None (a caller's header is never worth an error)."""
    if value is None or not 1 <= len(value) <= MAX_HEADER_TRACE_CHARS:
        return None
    if len(value.strip()) == 0 or any(not 0x20 <= ord(char) <= 0x7E for char in value):
        return None
    return value


def _log_fields(summary: RequestSummary, request_id: str, http_status: int, latency_ms: int, traceparent: str | None) -> dict[str, Any]:
    fields: dict[str, Any] = {
        "endpoint": summary.endpoint,
        "http_status": http_status,
        "latency_ms": latency_ms,
        "provider": summary.provider,
        "model": summary.model,
        "source_language": summary.source_language,
        "target_language": summary.target_language,
        "items": summary.items,
        "chars": summary.chars,
        "failed_items": summary.failed_items,
        "error_kind": summary.error_kind,
        "tenant_id": summary.tenant_id,
        "service_id": summary.service_id,
        "caller_trace_id": summary.caller_trace_id,
        "request_id": request_id,
    }
    if traceparent is not None:
        fields["traceparent"] = traceparent
    return fields


def _stack_without_message(exc: BaseException) -> str:
    """The frames of the traceback only: the exception message is left out because it may quote the request."""
    return "".join(traceback.format_tb(exc.__traceback__))


class RequestContextMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        request_id = new_request_id()
        headers = Headers(scope=scope)
        caller_header = valid_trace_value(headers.get(REQUEST_ID_HEADER))
        traceparent = valid_trace_value(headers.get(TRACEPARENT_HEADER))
        initial_endpoint = f"{scope['method']} {scope['path']}"
        summary = RequestSummary(endpoint=initial_endpoint, caller_trace_id=caller_header)
        state = scope.setdefault("state", {})
        state["request_id"] = request_id
        state["summary"] = summary

        structlog.contextvars.clear_contextvars()
        bound: dict[str, Any] = {"request_id": request_id}
        if caller_header is not None:
            bound["caller_trace_id"] = caller_header
        if traceparent is not None:
            bound["traceparent"] = traceparent
        structlog.contextvars.bind_contextvars(**bound)

        status_code: int | None = None
        response_started = False
        aborted = False
        started = time.perf_counter()

        async def send_with_id(message: Message) -> None:
            nonlocal status_code, response_started
            if message["type"] == "http.response.start":
                status_code = message["status"]
                response_started = True
                MutableHeaders(scope=message)[REQUEST_ID_HEADER] = request_id
            await send(message)

        try:
            await self.app(scope, receive, send_with_id)
        except Exception as exc:
            log.error("unhandled_exception", request_id=request_id, exception_class=f"{type(exc).__module__}.{type(exc).__qualname__}",
                      stack_trace=_stack_without_message(exc))
            if not response_started:
                await JSONResponse({"detail": INTERNAL_ERROR_DETAIL}, status_code=500)(scope, receive, send_with_id)
        except BaseException:
            aborted = True                  # cancelled: the client went away
            raise
        finally:
            latency_ms = int((time.perf_counter() - started) * 1000)
            if status_code is None:
                status_code = CLIENT_CLOSED_REQUEST if aborted else 500
            if summary.endpoint == initial_endpoint:
                summary.endpoint = _route_endpoint(scope, summary.endpoint)
            fields = _log_fields(summary, request_id, status_code, latency_ms, traceparent)
            (log.error if status_code >= 500 else log.info)("request", **fields)
            if not aborted:
                await _store(scope, summary, request_id, status_code, latency_ms)
            structlog.contextvars.clear_contextvars()


def _route_endpoint(scope: Scope, fallback: str) -> str:
    """'GET /v1/requests/{request_id}' instead of the concrete path, so the log and the table group by endpoint, not by id."""
    route_path = getattr(scope.get("route"), "path", None)
    return fallback if route_path is None else f"{scope['method']} {route_path}"


async def _store(scope: Scope, summary: RequestSummary, request_id: str, http_status: int, latency_ms: int) -> None:
    """Write the request_log row when it is switched on and the call is attributable. A failure or a timeout is logged, never raised."""
    app = scope.get("app")
    settings = getattr(getattr(app, "state", None), "settings", None)
    sessionmaker = getattr(getattr(app, "state", None), "sessionmaker", None)
    if settings is None or sessionmaker is None or settings.REQUEST_LOG_DB is False:
        return
    if summary.tenant_id is None or summary.service_id is None:
        return
    try:
        await asyncio.wait_for(
            record_request(sessionmaker, summary, request_id=request_id, http_status=http_status, latency_ms=latency_ms),
            timeout=REQUEST_LOG_WRITE_TIMEOUT_SECONDS)
    except Exception as exc:
        log.warning("request_log_write_failed", request_id=request_id, exception_class=type(exc).__name__)
