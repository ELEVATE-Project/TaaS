from __future__ import annotations

import uuid

import pytest

from tests.helpers_ops import FakeClock, build_test_app, capture_logs, client_for
from translation_service.auth import TOKEN_PREFIX
from translation_service.limits import (
    SERVICE_TOKEN_PREFIX,
    FixedWindowRateLimiter,
    RateLimited,
    RequestLimitsMiddleware,
    enforce_rate_limit,
    is_service_token_header,
)

BODY_TOO_LARGE = {"detail": "Request body too large."}
RATE_LIMITED = {"detail": "Rate limit exceeded."}


async def chunks(*parts: bytes):
    for part in parts:
        yield part


# ---------------------------------------------------------------- body size
async def test_a_body_within_the_limit_passes():
    async with client_for(build_test_app(max_bytes=10)) as client:
        response = await client.post("/echo", content=b"0123456789")
    assert (response.status_code, response.json()) == (200, {"bytes": 10})


async def test_content_length_over_the_limit_is_refused_with_413_and_a_request_id():
    async with client_for(build_test_app(max_bytes=10)) as client:
        response = await client.post("/echo", content=b"0123456789A")
    assert response.status_code == 413
    assert response.json() == BODY_TOO_LARGE
    assert response.headers["X-Request-ID"].startswith("req_")


async def test_the_handler_is_not_run_when_the_header_already_says_too_large():
    app = build_test_app(max_bytes=5)
    reached = []

    @app.post("/spy")
    async def spy():
        reached.append(True)
        return {}

    async with client_for(app) as client:
        response = await client.post("/spy", content=b"123456")
    assert response.status_code == 413 and reached == []


async def test_a_streamed_body_without_content_length_is_refused_while_it_is_read():
    async with client_for(build_test_app(max_bytes=10)) as client:
        response = await client.post("/echo", content=chunks(b"12345", b"67890", b"X"))
    assert response.status_code == 413
    assert response.json() == BODY_TOO_LARGE


async def test_a_streamed_body_exactly_at_the_limit_passes():
    async with client_for(build_test_app(max_bytes=10)) as client:
        response = await client.post("/echo", content=chunks(b"12345", b"67890"))
    assert (response.status_code, response.json()) == (200, {"bytes": 10})


async def test_a_lying_content_length_does_not_get_past_the_limit():
    async with client_for(build_test_app(max_bytes=10)) as client:
        response = await client.post("/echo", content=chunks(b"x" * 11), headers={"Content-Length": "3"})
    assert response.status_code == 413
    assert response.json() == BODY_TOO_LARGE


async def test_a_non_numeric_content_length_is_counted_by_the_bytes_that_arrive():
    async with client_for(build_test_app(max_bytes=10)) as client:
        response = await client.post("/echo", content=chunks(b"x" * 11), headers={"Content-Length": "many"})
    assert response.status_code == 413


async def test_the_size_limit_also_applies_to_the_exempt_paths():
    app = build_test_app(max_bytes=3, rate_limit=1, clock=FakeClock())

    @app.post("/health")
    async def health_post():
        return {}

    async with client_for(app) as client:
        response = await client.post("/health", content=b"too long for the limit")
    assert response.status_code == 413


async def test_the_413_is_one_clean_summary_line_at_info():
    capture = capture_logs()
    async with client_for(build_test_app(max_bytes=3)) as client:
        await client.post("/echo", content=b"toolong")
    (line,) = capture.events("request")
    assert (line["http_status"], line["level"]) == (413, "info")


# ---------------------------------------------------------------- rate limit
SERVICE_A = "00000000-0000-0000-0000-00000000000a"
SERVICE_B = "00000000-0000-0000-0000-00000000000b"


async def authed(client, service: str, token: str = "svc_whatever"):
    return await client.get("/authed", headers={"X-Service": service, "Authorization": f"Bearer {token}"})


async def test_rate_limit_off_by_default_lets_everything_through():
    async with client_for(build_test_app(rate_limit=0)) as client:
        authed_statuses = {(await authed(client, SERVICE_A)).status_code for _ in range(30)}
        anonymous_statuses = {(await client.get("/ping")).status_code for _ in range(30)}
    assert authed_statuses == {200} and anonymous_statuses == {200}


async def test_calls_of_a_service_over_the_limit_get_429_with_retry_after_until_the_window_ends():
    clock = FakeClock()
    async with client_for(build_test_app(rate_limit=3, clock=clock)) as client:
        assert [(await authed(client, SERVICE_A)).status_code for _ in range(3)] == [200, 200, 200]
        clock.advance(20)
        refused = await authed(client, SERVICE_A)
        assert refused.status_code == 429
        assert refused.json() == RATE_LIMITED
        assert refused.headers["Retry-After"] == "40"
        assert refused.headers["X-Request-ID"].startswith("req_")
        clock.advance(40)
        assert (await authed(client, SERVICE_A)).status_code == 200


async def test_each_calling_service_has_its_own_window():
    async with client_for(build_test_app(rate_limit=1, clock=FakeClock())) as client:
        assert (await authed(client, SERVICE_A)).status_code == 200
        assert (await authed(client, SERVICE_A)).status_code == 429
        assert (await authed(client, SERVICE_B)).status_code == 200


async def test_the_limit_is_per_service_not_per_token_header_variant():
    """The old key was the header: one token written in 64 letter cases was 64 callers. The key is the service now."""
    async with client_for(build_test_app(rate_limit=2, clock=FakeClock())) as client:
        statuses = []
        for scheme in ("Bearer", "bearer", "BEARER", "bEARER", "Bearer"):
            response = await client.get("/authed", headers={"X-Service": SERVICE_A, "Authorization": f"{scheme} svc_same"})
            statuses.append(response.status_code)
    assert statuses == [200, 200, 429, 429, 429]


async def test_a_flood_of_invented_tokens_does_not_touch_a_real_services_window():
    clock = FakeClock()
    app = build_test_app(rate_limit=2, clock=clock)
    async with client_for(app) as client:
        assert (await authed(client, SERVICE_A)).status_code == 200
        for index in range(300):                       # invented tokens never get as far as the per-service limit
            await client.get("/ping", headers={"Authorization": f"Bearer svc_invented{index}"})
            await client.get("/ping", headers={"Authorization": f"Basic invented{index}"})
        assert (await authed(client, SERVICE_A)).status_code == 200
        assert (await authed(client, SERVICE_A)).status_code == 429
        assert (await authed(client, SERVICE_B)).status_code == 200      # a service that was never seen is not pushed into a shared window


async def test_requests_that_do_not_look_like_a_service_token_share_one_window_of_ten_times_the_limit():
    clock = FakeClock()
    async with client_for(build_test_app(rate_limit=2, clock=clock)) as client:
        headers = [{}, {"Authorization": "Basic abc"}, {"Authorization": "Bearer nonsense"}, {"Authorization": "junk"},
                   {"Authorization": "Bearer svc_"}]
        statuses = [(await client.get("/ping", headers=headers[n % len(headers)])).status_code for n in range(22)]
        assert statuses == [200] * 20 + [429, 429]
        refused = await client.get("/ping")
        assert refused.json() == RATE_LIMITED and refused.headers["Retry-After"] == "60"
        clock.advance(60)
        assert (await client.get("/ping")).status_code == 200


async def test_a_well_formed_header_is_not_counted_before_authentication():
    async with client_for(build_test_app(rate_limit=1, clock=FakeClock())) as client:
        statuses = {(await client.get("/ping", headers={"Authorization": "Bearer svc_token"})).status_code for _ in range(50)}
    assert statuses == {200}


async def test_health_and_ready_are_exempt_from_the_rate_limit():
    app = build_test_app(rate_limit=1, clock=FakeClock())

    @app.get("/health")
    async def health():
        return {}

    @app.get("/ready")
    async def ready():
        return {}

    async with client_for(app) as client:
        for _ in range(30):                           # far above the shared window of 10 x 1
            assert (await client.get("/health")).status_code == 200
            assert (await client.get("/ready")).status_code == 200


async def test_the_authorization_header_is_never_logged_by_a_refused_call():
    capture = capture_logs()
    async with client_for(build_test_app(rate_limit=1, clock=FakeClock())) as client:
        await authed(client, SERVICE_A, token="svc_super_secret_token")
        await authed(client, SERVICE_A, token="svc_super_secret_token")
    assert "svc_super_secret_token" not in capture.raw()
    assert [line["http_status"] for line in capture.events("request")] == [200, 429]


@pytest.mark.parametrize("header, expected", [
    ("Bearer svc_x", True), ("bearer svc_x", True), ("BEARER svc_x", True),
    (None, False), ("", False), ("svc_x", False), ("Basic svc_x", False), ("Bearer", False), ("Bearer ", False), ("Bearer  svc_x", False),
    ("Bearer svc_x extra", False), ("Bearer notsvc_x", False), ("Bearer svc_", False), (" Bearer svc_x", False), ("Bearer svc_x ", False),
])
def test_the_shape_of_a_service_token_header(header, expected):
    assert is_service_token_header(header) is expected


def test_the_token_prefix_is_the_one_auth_uses():
    assert SERVICE_TOKEN_PREFIX == TOKEN_PREFIX


# ---------------------------------------------------------------- the limiter itself
def hits(limiter: FixedWindowRateLimiter, key: str) -> int | None:
    """None when the hit was allowed, else the Retry-After seconds."""
    try:
        limiter.hit(key)
    except RateLimited as limited:
        return int(limited.headers["Retry-After"])
    return None


def test_the_limiter_counts_a_window_per_key():
    clock = FakeClock()
    limiter = FixedWindowRateLimiter(2, clock=clock)
    assert [hits(limiter, "a"), hits(limiter, "a"), hits(limiter, "a")] == [None, None, 60]
    clock.advance(0.2)
    assert hits(limiter, "a") == 60          # 59.8 seconds left rounds up to a whole second
    assert hits(limiter, "b") is None


def test_retry_after_is_at_least_one_second():
    clock = FakeClock()
    limiter = FixedWindowRateLimiter(1, clock=clock)
    hits(limiter, "a")
    clock.advance(59.9999)
    assert hits(limiter, "a") == 1


def test_a_refused_call_does_not_extend_the_window():
    clock = FakeClock()
    limiter = FixedWindowRateLimiter(1, clock=clock)
    hits(limiter, "a")
    for _ in range(5):
        clock.advance(10)
        assert hits(limiter, "a") is not None
    clock.advance(10)
    assert hits(limiter, "a") is None        # 60 seconds after the first call


def test_limit_zero_is_off_and_keeps_nothing():
    limiter = FixedWindowRateLimiter(0)
    assert [hits(limiter, "a") for _ in range(100)] == [None] * 100
    assert limiter.tracked == 0


def test_one_entry_per_key_so_memory_follows_the_number_of_services():
    limiter = FixedWindowRateLimiter(5, clock=FakeClock())
    for _ in range(100):
        hits(limiter, "svc-a")
        hits(limiter, "svc-b")
    assert limiter.tracked == 2


def test_expired_windows_are_dropped_so_memory_follows_the_live_keys():
    clock = FakeClock()
    limiter = FixedWindowRateLimiter(5, clock=clock)
    for index in range(100):
        hits(limiter, f"service-{index}")
    assert limiter.tracked == 100
    clock.advance(61)
    hits(limiter, "newcomer")
    assert limiter.tracked == 1


def test_the_safety_net_bounds_the_table_even_for_a_flood_of_distinct_keys():
    clock = FakeClock()
    limiter = FixedWindowRateLimiter(5, clock=clock, max_keys=50)
    for index in range(5000):
        clock.advance(0.001)
        hits(limiter, f"service-{index}")
        assert limiter.tracked <= 50


def test_the_rate_limited_error_is_a_429_with_the_documented_body():
    error = RateLimited(7)
    assert (error.status_code, error.detail, error.headers) == (429, "Rate limit exceeded.", {"Retry-After": "7"})


@pytest.mark.parametrize("kwargs", [{"limit": -1}, {"limit": 1, "max_keys": 0}])
def test_the_limiter_refuses_nonsense_bounds(kwargs):
    with pytest.raises(ValueError):
        FixedWindowRateLimiter(**kwargs)


def test_the_middleware_keeps_the_scaffold_constructor():
    middleware = RequestLimitsMiddleware(None, max_bytes=5, rate_limit_per_minute=0)
    assert (middleware.max_bytes, middleware.rate_limit_per_minute) == (5, 0)


def test_an_app_without_settings_has_no_rate_limit():
    from fastapi import FastAPI
    from starlette.requests import Request

    app = FastAPI()
    request = Request({"type": "http", "app": app, "headers": [], "method": "GET", "path": "/"})
    for _ in range(100):
        enforce_rate_limit(request, uuid.UUID(int=1))
