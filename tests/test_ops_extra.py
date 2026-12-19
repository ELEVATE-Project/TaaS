"""Behaviours of logging, tracing and limits that only show up mid-request, at a boundary, or when a request is cut short."""
from __future__ import annotations

import asyncio
import uuid
from typing import Annotated

import pytest
from fastapi import Depends, FastAPI, Request

from tests.conftest import make_settings
from tests.helpers_auth import add_service, add_tenant
from tests.helpers_ops import FakeClock, FakeRegistry, FakeSessionmaker, build_test_app, capture_logs, client_for
from translation_service.auth import AuthContext, get_auth_context
from translation_service.limits import BodyTooLarge, FixedWindowRateLimiter, RateLimited, RequestLimitsMiddleware
from translation_service.log import REDACTED, get_logger
from translation_service.main import create_app
from translation_service.tracing import RequestContextMiddleware, summary_of


# ---------------------------------------------------------------- (a) trace fields on lines written in the middle of a request
async def test_a_line_written_mid_request_carries_traceparent_and_the_caller_trace_id():
    capture = capture_logs()
    app = build_test_app()

    @app.get("/mid")
    async def mid():
        get_logger("route").info("halfway")
        return {}

    traceparent = "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"
    async with client_for(app) as client:
        response = await client.get("/mid", headers={"traceparent": traceparent, "X-Request-ID": "workflow-9"})
    (halfway,) = capture.events("halfway")
    assert halfway["traceparent"] == traceparent
    assert halfway["caller_trace_id"] == "workflow-9"
    assert halfway["request_id"] == response.headers["X-Request-ID"]


async def test_the_context_of_one_request_does_not_leak_into_the_next():
    capture = capture_logs()
    app = build_test_app()

    @app.get("/mid")
    async def mid():
        get_logger("route").info("halfway")
        return {}

    async with client_for(app) as client:
        await client.get("/mid", headers={"traceparent": "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01", "X-Request-ID": "one"})
        await client.get("/mid")
    first, second = capture.events("halfway")
    assert "traceparent" in first and "traceparent" not in second
    assert "caller_trace_id" not in second


# ---------------------------------------------------------------- (b) and (c) the caller is bound once authentication has accepted it
async def authenticated_app(pg, *granted: str):
    async with pg.sessionmaker() as session:
        for tenant in granted:
            await add_tenant(session, tenant)
        service_id, token = await add_service(session, "svc-case", list(granted))
    app = create_app(make_settings(), sessionmaker=pg.sessionmaker, registry=FakeRegistry())

    @app.get("/who")
    async def who(auth: Annotated[AuthContext, Depends(get_auth_context)]):
        get_logger("route").info("after_auth")
        return {"tenant_id": auth.tenant_id, "service_id": str(auth.service_id)}

    return app, service_id, token


async def test_a_line_written_after_authentication_names_the_tenant_and_the_service(pg):
    app, service_id, token = await authenticated_app(pg, "tenant-a")
    capture = capture_logs()
    async with client_for(app) as client:
        response = await client.get("/who", headers={"Authorization": f"Bearer {token}", "X-Tenant-Id": "tenant-a"})
    assert response.status_code == 200
    (line,) = capture.events("after_auth")
    assert (line["tenant_id"], line["service_id"]) == ("tenant-a", str(service_id))
    assert line["request_id"] == response.headers["X-Request-ID"]


async def test_a_tenant_id_keeps_its_case(pg):
    app, _, token = await authenticated_app(pg, "Tenant-A")
    async with client_for(app) as client:
        granted = await client.get("/who", headers={"Authorization": f"Bearer {token}", "X-Tenant-Id": "Tenant-A"})
        other_case = await client.get("/who", headers={"Authorization": f"Bearer {token}", "X-Tenant-Id": "tenant-a"})
    assert (granted.status_code, granted.json()["tenant_id"]) == (200, "Tenant-A")
    assert other_case.status_code == 403            # another spelling is another tenant


# ---------------------------------------------------------------- (d) limits
def refusal_seconds(limiter: FixedWindowRateLimiter, key: str) -> int | None:
    try:
        limiter.hit(key)
    except RateLimited as limited:
        return int(limited.headers["Retry-After"])
    return None


def test_a_window_expires_exactly_at_its_boundary_and_not_a_moment_before():
    clock = FakeClock(1000.0)
    limiter = FixedWindowRateLimiter(1, clock=clock)
    limiter.hit("svc")
    clock.advance(59.999)
    assert refusal_seconds(limiter, "svc") == 1
    clock.advance(0.001)                      # exactly 60 seconds after the first hit
    assert refusal_seconds(limiter, "svc") is None
    assert refusal_seconds(limiter, "svc") == 60


def test_the_boundary_holds_for_a_window_that_is_not_a_minute():
    clock = FakeClock(0.0)
    limiter = FixedWindowRateLimiter(1, window_seconds=10, clock=clock)
    limiter.hit("svc")
    clock.advance(9.5)
    assert refusal_seconds(limiter, "svc") == 1
    clock.advance(0.5)
    assert refusal_seconds(limiter, "svc") is None


SERVICE_A = "00000000-0000-0000-0000-00000000000a"


async def test_the_shared_unauthenticated_window_and_the_service_windows_count_separately():
    clock = FakeClock()
    app = build_test_app(rate_limit=1, clock=clock)
    async with client_for(app) as client:
        anonymous = [(await client.get("/ping")).status_code for _ in range(11)]
        assert anonymous == [200] * 10 + [429]            # 10 x the limit, for everybody together
        # the service has spent nothing: the shared window did not touch its own
        assert (await client.get("/authed", headers={"X-Service": SERVICE_A, "Authorization": "Bearer svc_t"})).status_code == 200
        assert (await client.get("/authed", headers={"X-Service": SERVICE_A, "Authorization": "Bearer svc_t"})).status_code == 429
        # and the service being used up does not close the shared window after it reopens
        clock.advance(60)
        assert (await client.get("/ping")).status_code == 200


def two_chunks():
    """A 7 byte body in two pieces, for a limit of 5."""
    return iter([{"type": "http.request", "body": b"123", "more_body": True},
                 {"type": "http.request", "body": b"4567", "more_body": False}])


# a bare ASGI app: sends its response head, then reads the body past the limit
async def read_past_the_limit(scope, receive, send):
    await send({"type": "http.response.start", "status": 200, "headers": []})
    while True:
        message = await receive()
        if message["type"] == "http.request" and not message.get("more_body", False):
            break
    await send({"type": "http.response.body", "body": b"never reached"})


async def test_an_app_that_already_started_its_response_is_not_given_a_second_one_when_the_body_is_too_big():
    middleware = RequestLimitsMiddleware(read_past_the_limit, max_bytes=5, rate_limit_per_minute=0)
    chunks = two_chunks()
    sent: list[dict] = []

    async def receive():
        return next(chunks)

    async def send(message):
        sent.append(message)

    scope = {"type": "http", "method": "POST", "path": "/echo", "headers": [], "query_string": b""}
    with pytest.raises(BodyTooLarge):
        await middleware(scope, receive, send)
    assert [message["type"] for message in sent] == ["http.response.start"]       # no 413 on top of a response that has begun


async def test_the_same_overrun_before_any_response_is_a_413():
    async def reads_first(scope, receive, send):
        while (await receive()).get("more_body", False):
            pass

    middleware = RequestLimitsMiddleware(reads_first, max_bytes=5, rate_limit_per_minute=0)
    chunks = two_chunks()
    sent: list[dict] = []

    async def receive():
        return next(chunks)

    async def send(message):
        sent.append(message)

    await middleware({"type": "http", "method": "POST", "path": "/x", "headers": [], "query_string": b""}, receive, send)
    assert sent[0]["status"] == 413


# ---------------------------------------------------------------- (e) a request cut short
async def test_a_request_that_is_cancelled_mid_flight_is_logged_as_499_and_leaves_no_row():
    capture = capture_logs()
    sessionmaker = FakeSessionmaker()
    started = asyncio.Event()
    app = FastAPI()
    app.state.settings = make_settings(REQUEST_LOG_DB=True)
    app.state.sessionmaker = sessionmaker
    app.add_middleware(RequestContextMiddleware)

    @app.get("/slow")
    async def slow(request: Request):
        summary = summary_of(request)
        summary.tenant_id = "tenant-a"                 # attributable, so a row WOULD be written for a finished call
        summary.service_id = str(uuid.UUID(int=1))
        started.set()
        await asyncio.sleep(30)

    async def receive():
        await asyncio.sleep(30)
        return {"type": "http.disconnect"}

    sent: list[dict] = []

    async def send(message):
        sent.append(message)

    scope = {"type": "http", "method": "GET", "path": "/slow", "raw_path": b"/slow", "headers": [], "query_string": b"", "root_path": "",
             "scheme": "http", "http_version": "1.1", "server": ("test", 80), "client": ("c", 1)}
    task = asyncio.create_task(app(scope, receive, send))
    await asyncio.wait_for(started.wait(), timeout=5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    (line,) = capture.events("request")
    assert (line["http_status"], line["level"], line["endpoint"]) == (499, "info", "GET /slow")
    assert sessionmaker.calls == []
    assert sent == []                                  # nothing was written to a client that is gone


# ---------------------------------------------------------------- (f) log content rules
@pytest.mark.parametrize("key", ["body_text", "request_body_text", "responseBody", "body"])
def test_a_body_field_stays_redacted_even_when_payload_logging_is_on(key):
    capture = capture_logs(LOG_PAYLOADS=True)
    get_logger("t").info("event", **{key: "visible?"})
    assert capture.lines()[0][key] == REDACTED
    assert "visible?" not in capture.raw()


def test_a_kannada_value_in_a_harmless_field_is_written_as_is_not_as_escapes():
    capture = capture_logs()
    get_logger("t").info("event", provider_note="ವ್ಯವಸಾಯ")
    assert "ವ್ಯವಸಾಯ" in capture.raw()
    assert "\\u" not in capture.raw()
    assert capture.lines()[0]["provider_note"] == "ವ್ಯವಸಾಯ"
