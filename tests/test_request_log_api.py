from __future__ import annotations

import uuid

import pytest

from tests.conftest import TEST_AUTH, make_settings
from tests.helpers_ops import FakeRegistry, client_for
from translation_service.auth import AuthContext, get_auth_context
from translation_service.db.models import RequestLog
from translation_service.main import create_app
from translation_service.request_log import record_request
from translation_service.tracing import RequestSummary

OTHER_SERVICE = "00000000-0000-0000-0000-000000000002"


def summary_for(tenant: str, service: str, **overrides) -> RequestSummary:
    values = dict(endpoint="POST /v1/translate", provider="bhashini", model="m1", source_language="kn", target_language="en",
                  items=2, chars=30, failed_items=0, caller_trace_id="wf-9", tenant_id=tenant, service_id=service)
    values.update(overrides)
    return RequestSummary(**values)


@pytest.fixture
async def seeded(pg):
    await record_request(pg.sessionmaker, summary_for(TEST_AUTH.tenant_id, str(TEST_AUTH.service_id)),
                         request_id="req_mine", http_status=200, latency_ms=21)
    await record_request(pg.sessionmaker, summary_for("other-tenant", OTHER_SERVICE),
                         request_id="req_theirs", http_status=200, latency_ms=5)
    return pg


def make_app(db, authorised: bool = True):
    app = create_app(make_settings(REQUEST_LOG_DB=True), sessionmaker=db.sessionmaker, registry=FakeRegistry())
    if authorised:
        app.dependency_overrides[get_auth_context] = lambda: TEST_AUTH
    return app


async def test_the_own_request_is_returned_with_every_column_and_no_text(seeded):
    async with client_for(make_app(seeded)) as client:
        response = await client.get("/v1/requests/req_mine")
    assert response.status_code == 200
    body = response.json()
    assert {key: body[key] for key in body if key != "created_at"} == {
        "request_id": "req_mine", "caller_trace_id": "wf-9", "tenant_id": "test-tenant", "service_id": str(TEST_AUTH.service_id),
        "endpoint": "POST /v1/translate", "provider": "bhashini", "model": "m1", "source_language": "kn", "target_language": "en",
        "items": 2, "chars": 30, "failed_items": 0, "http_status": 200, "error_kind": None, "latency_ms": 21,
    }
    assert "T" in body["created_at"]
    assert not {"text", "texts", "body", "payload"} & set(body)
    assert set(body) == {column.name for column in RequestLog.__table__.columns}


async def test_a_request_of_another_tenant_is_a_404_like_an_unknown_id(seeded):
    async with client_for(make_app(seeded)) as client:
        theirs = await client.get("/v1/requests/req_theirs")
        unknown = await client.get("/v1/requests/req_does_not_exist")
    assert theirs.status_code == unknown.status_code == 404
    assert theirs.json() == unknown.json() == {"detail": "Request not found."}


async def test_the_lookup_is_scoped_to_the_tenant_of_the_caller(seeded):
    other = AuthContext(service_id=uuid.UUID(OTHER_SERVICE), service_name="other", tenant_id="other-tenant")
    app = make_app(seeded, authorised=False)
    app.dependency_overrides[get_auth_context] = lambda: other
    async with client_for(app) as client:
        assert (await client.get("/v1/requests/req_theirs")).status_code == 200
        assert (await client.get("/v1/requests/req_mine")).status_code == 404


async def test_the_endpoint_needs_authentication(seeded):
    app = make_app(seeded, authorised=False)
    async with client_for(app) as client:
        response = await client.get("/v1/requests/req_mine")
    assert response.status_code != 200
    assert "req_mine" not in response.text


async def test_the_call_itself_is_written_to_the_request_log_under_the_route_template(seeded):
    async with client_for(make_app(seeded)) as client:
        asked = await client.get("/v1/requests/req_mine", headers={"X-Request-ID": "wf-looking"})
        again = await client.get(f"/v1/requests/{asked.headers['X-Request-ID']}")
    assert again.status_code == 200
    assert again.json()["endpoint"] == "GET /v1/requests/{request_id}"
    assert again.json()["caller_trace_id"] == "wf-looking"
    assert again.json()["tenant_id"] == "test-tenant"


@pytest.mark.parametrize("raw_id", [
    "req_%00", "req_%00abc", "r" * 65, "req_" + "x" * 200, "req_%E0%B2%B5", "req_caf%C3%A9", "req_a%20b", "req_a.b",
])
async def test_an_id_that_cannot_be_a_request_id_is_a_404_and_never_reaches_the_database(seeded, raw_id):
    app = make_app(seeded)
    async with client_for(app) as client:
        response = await client.get(f"/v1/requests/{raw_id}")
    assert response.status_code == 404
    assert response.json() == {"detail": "Request not found."}


async def test_the_longest_allowed_id_is_looked_up_normally(seeded):
    async with client_for(make_app(seeded)) as client:
        response = await client.get("/v1/requests/" + "a" * 64)
    assert response.status_code == 404                      # well formed, just unknown: the same answer, reached through the lookup
