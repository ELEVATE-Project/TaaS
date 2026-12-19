"""The per-service rate limit as the real authentication applies it (Postgres): after the token and the tenant are accepted."""
from __future__ import annotations

from sqlalchemy import select

from tests.conftest import make_settings
from tests.helpers_auth import add_service, add_tenant
from tests.helpers_ops import FakeClock, FakeRegistry, client_for
from translation_service.db.models import RequestLog
from translation_service.limits import FixedWindowRateLimiter
from translation_service.main import create_app


async def make_app(pg, limit: int, clock: FakeClock | None = None):
    """The real app on a scratch database with two calling services of tenant t1. Returns (app, token of one, token of two)."""
    async with pg.sessionmaker() as session:
        await add_tenant(session, "t1")
        _, first_token = await add_service(session, "svc-one", ["t1"])
        _, second_token = await add_service(session, "svc-two", ["t1"])
    app = create_app(make_settings(RATE_LIMIT_PER_MINUTE=limit, REQUEST_LOG_DB=True), sessionmaker=pg.sessionmaker, registry=FakeRegistry())
    if clock is not None:
        app.state.rate_limiter = FixedWindowRateLimiter(limit, clock=clock)
    return app, first_token, second_token


async def call(client, token: str, tenant: str = "t1"):
    return await client.get("/v1/requests/req_none", headers={"Authorization": f"Bearer {token}", "X-Tenant-Id": tenant})


async def test_a_service_gets_429_after_its_limit_and_another_service_does_not(pg):
    app, first, second = await make_app(pg, 2, FakeClock())
    async with client_for(app) as client:
        assert [(await call(client, first)).status_code for _ in range(2)] == [404, 404]       # authenticated: the id is just unknown
        refused = await call(client, first)
        assert refused.status_code == 429
        assert refused.json() == {"detail": "Rate limit exceeded."}
        assert refused.headers["Retry-After"] == "60"
        assert refused.headers["X-Request-ID"].startswith("req_")
        assert (await call(client, second)).status_code == 404


async def test_the_limiter_is_created_from_the_setting_when_nobody_installed_one(pg):
    app, first, _ = await make_app(pg, 1)
    async with client_for(app) as client:
        assert (await call(client, first)).status_code == 404
        assert (await call(client, first)).status_code == 429
    assert app.state.rate_limiter.limit == 1


async def test_no_limiter_state_and_no_429_when_the_setting_is_zero(pg):
    app, first, _ = await make_app(pg, 0)
    async with client_for(app) as client:
        assert {(await call(client, first)).status_code for _ in range(10)} == {404}
    assert app.state.rate_limiter.tracked == 0


async def test_requests_that_fail_authentication_do_not_use_up_the_limit_of_a_service(pg):
    app, first, _ = await make_app(pg, 1, FakeClock())
    async with client_for(app) as client:
        wrong_tenant = await call(client, first, tenant="not-granted")
        bad_token = await call(client, "svc_" + "x" * 43)
        assert (wrong_tenant.status_code, bad_token.status_code) == (403, 401)
        assert (await call(client, first)).status_code == 404          # the service's one request of the minute is still unspent


async def test_a_429_of_an_authenticated_service_is_recorded_in_the_request_log(pg):
    app, first, _ = await make_app(pg, 1, FakeClock())
    async with client_for(app) as client:
        await call(client, first)
        refused = await call(client, first)
    async with pg.sessionmaker() as session:
        rows = {row.request_id: row for row in (await session.execute(select(RequestLog))).scalars()}
    assert rows[refused.headers["X-Request-ID"]].http_status == 429
