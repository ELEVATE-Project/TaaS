"""Authentication: token helpers, header parsing, and every error case against a real scratch database."""
from __future__ import annotations

import re
from typing import Annotated

import httpx
import pytest
from fastapi import Depends, FastAPI
from sqlalchemy import select, update

from tests.helpers_auth import add_service, add_tenant, make_auth_app
from translation_service.auth import (
    TOKEN_PREFIX,
    AuthContext,
    generate_token,
    get_auth_context,
    hash_token,
    parse_bearer_token,
)
from translation_service.db.models import CallingService, Tenant

MALFORMED = {"detail": "Missing or malformed Authorization header."}
INVALID = {"detail": "Invalid bearer token."}
NO_TENANT = {"detail": "Missing X-Tenant-Id header."}


def forbidden(tenant_id: str) -> dict:
    return {"detail": f"Service is not authorised to act on behalf of tenant '{tenant_id}'."}


def client_for(app: FastAPI) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


def headers(token: str | None, tenant: str | None = "mitra", scheme: str = "Bearer") -> dict[str, str]:
    result: dict[str, str] = {}
    if token is not None:
        result["Authorization"] = f"{scheme} {token}"
    if tenant is not None:
        result["X-Tenant-Id"] = tenant
    return result


# ------------------------------------------------------------------ token helpers
def test_a_generated_token_has_the_svc_prefix_and_43_url_safe_characters():
    token = generate_token()
    assert re.fullmatch(r"svc_[A-Za-z0-9_-]{43}", token) is not None
    assert token.startswith(TOKEN_PREFIX)


def test_generated_tokens_are_unique():
    assert len({generate_token() for _ in range(200)}) == 200


def test_the_hash_is_sha256_hex_of_the_utf8_token():
    # a known SHA-256 test vector pins the algorithm
    assert hash_token("abc") == "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"


def test_the_hash_is_64_lowercase_hex_characters_and_differs_per_token():
    first, second = hash_token(generate_token()), hash_token(generate_token())
    assert re.fullmatch(r"[0-9a-f]{64}", first) is not None
    assert first != second


# ------------------------------------------------------------------ header parsing (no database)
@pytest.mark.parametrize("value", ["Bearer svc_x", "bearer svc_x", "BEARER svc_x", "BeArEr svc_x"])
def test_the_scheme_is_case_insensitive(value):
    assert parse_bearer_token(value) == "svc_x"


@pytest.mark.parametrize("value", [
    None, "", " ", "Bearer", "Bearer ", "Bearer  svc_x", " Bearer svc_x", "Bearer svc_x ", "Bearer a b", "Bearer a  b",
    "Basic svc_x", "Token svc_x", "svc_x", "Bearer\tsvc_x", "Bearersvc_x", "Bearer svc_x\t",
])
def test_a_malformed_authorization_header_is_refused(value):
    with pytest.raises(Exception) as caught:
        parse_bearer_token(value)
    assert caught.value.status_code == 401
    assert caught.value.detail == MALFORMED["detail"]


# ------------------------------------------------------------------ the dependency against a real database
async def test_a_valid_token_and_granted_tenant_is_accepted(pg):
    async with pg.sessionmaker() as session:
        await add_tenant(session, "mitra")
        service_id, token = await add_service(session, "analytics", ["mitra"])
    async with client_for(make_auth_app(pg.sessionmaker)) as client:
        response = await client.get("/whoami", headers=headers(token))
    assert response.status_code == 200
    assert response.json() == {"service_id": str(service_id), "service_name": "analytics", "tenant_id": "mitra"}


async def test_the_bearer_scheme_may_be_lower_case(pg):
    async with pg.sessionmaker() as session:
        await add_tenant(session, "mitra")
        _, token = await add_service(session, "analytics", ["mitra"])
    async with client_for(make_auth_app(pg.sessionmaker)) as client:
        response = await client.get("/whoami", headers=headers(token, scheme="bearer"))
    assert response.status_code == 200


async def test_the_tenant_header_is_trimmed(pg):
    async with pg.sessionmaker() as session:
        await add_tenant(session, "mitra")
        _, token = await add_service(session, "analytics", ["mitra"])
    async with client_for(make_auth_app(pg.sessionmaker)) as client:
        response = await client.get("/whoami", headers=headers(token, tenant="  mitra  "))
    assert response.status_code == 200
    assert response.json()["tenant_id"] == "mitra"


@pytest.mark.parametrize("authorization", [None, "", "Bearer", "Bearer a b", "Basic svc_x", "bearer  svc_x"])
async def test_missing_or_malformed_authorization_is_401(pg, authorization):
    request_headers = {"X-Tenant-Id": "mitra"}
    if authorization is not None:
        request_headers["Authorization"] = authorization
    async with client_for(make_auth_app(pg.sessionmaker)) as client:
        response = await client.get("/whoami", headers=request_headers)
    assert response.status_code == 401
    assert response.json() == MALFORMED


async def test_an_unknown_token_is_401_invalid(pg):
    async with pg.sessionmaker() as session:
        await add_tenant(session, "mitra")
        await add_service(session, "analytics", ["mitra"])
    async with client_for(make_auth_app(pg.sessionmaker)) as client:
        response = await client.get("/whoami", headers=headers(generate_token()))
    assert response.status_code == 401
    assert response.json() == INVALID


@pytest.mark.parametrize("token", ["not-a-service-token", "SVC_" + "a" * 43, "x" * 47, "svc"])
async def test_a_token_without_the_svc_prefix_is_401_invalid_not_a_crash(pg, token):
    async with client_for(make_auth_app(pg.sessionmaker)) as client:
        response = await client.get("/whoami", headers=headers(token))
    assert response.status_code == 401
    assert response.json() == INVALID


async def test_a_stored_hash_cannot_be_used_as_a_token(pg):
    async with pg.sessionmaker() as session:
        await add_tenant(session, "mitra")
        _, token = await add_service(session, "analytics", ["mitra"])
    async with client_for(make_auth_app(pg.sessionmaker)) as client:
        response = await client.get("/whoami", headers=headers("svc_" + hash_token(token)))
        with_hash_itself = await client.get("/whoami", headers=headers(hash_token(token)))
    assert response.status_code == 401
    assert with_hash_itself.status_code == 401


async def test_an_inactive_service_is_indistinguishable_from_an_unknown_token(pg):
    async with pg.sessionmaker() as session:
        await add_tenant(session, "mitra")
        _, inactive_token = await add_service(session, "retired", ["mitra"], active=False)
    async with client_for(make_auth_app(pg.sessionmaker)) as client:
        inactive = await client.get("/whoami", headers=headers(inactive_token))
        unknown = await client.get("/whoami", headers=headers(generate_token()))
    assert (inactive.status_code, inactive.json()) == (unknown.status_code, unknown.json()) == (401, INVALID)


async def test_the_token_is_checked_before_the_tenant_header(pg):
    async with client_for(make_auth_app(pg.sessionmaker)) as client:
        response = await client.get("/whoami", headers=headers(generate_token(), tenant=None))
    assert response.status_code == 401
    assert response.json() == INVALID


@pytest.mark.parametrize("tenant", [None, "", "   "])
async def test_a_missing_or_blank_tenant_header_is_400(pg, tenant):
    async with pg.sessionmaker() as session:
        await add_tenant(session, "mitra")
        _, token = await add_service(session, "analytics", ["mitra"])
    request_headers = {"Authorization": f"Bearer {token}"}
    if tenant is not None:
        request_headers["X-Tenant-Id"] = tenant
    async with client_for(make_auth_app(pg.sessionmaker)) as client:
        response = await client.get("/whoami", headers=request_headers)
    assert response.status_code == 400
    assert response.json() == NO_TENANT


async def test_an_inactive_tenant_is_403(pg):
    async with pg.sessionmaker() as session:
        await add_tenant(session, "closed", active=False)
        _, token = await add_service(session, "analytics", ["closed"])
    async with client_for(make_auth_app(pg.sessionmaker)) as client:
        response = await client.get("/whoami", headers=headers(token, "closed"))
    assert response.status_code == 403
    assert response.json() == forbidden("closed")


async def test_a_tenant_that_is_not_granted_is_403(pg):
    async with pg.sessionmaker() as session:
        await add_tenant(session, "mitra")
        await add_tenant(session, "katha")
        _, token = await add_service(session, "analytics", ["mitra"])
    async with client_for(make_auth_app(pg.sessionmaker)) as client:
        response = await client.get("/whoami", headers=headers(token, "katha"))
    assert response.status_code == 403
    assert response.json() == forbidden("katha")


async def test_an_unknown_tenant_gives_the_same_403_as_a_tenant_that_is_not_granted(pg):
    async with pg.sessionmaker() as session:
        await add_tenant(session, "mitra")
        await add_tenant(session, "katha")
        _, token = await add_service(session, "analytics", ["mitra"])
    async with client_for(make_auth_app(pg.sessionmaker)) as client:
        not_granted = await client.get("/whoami", headers=headers(token, "katha"))
        unknown = await client.get("/whoami", headers=headers(token, "nowhere"))
    assert not_granted.status_code == unknown.status_code == 403
    assert not_granted.json() == forbidden("katha")
    assert unknown.json() == forbidden("nowhere")
    assert not_granted.json()["detail"].replace("katha", "X") == unknown.json()["detail"].replace("nowhere", "X")


async def test_a_grant_of_another_service_does_not_help(pg):
    async with pg.sessionmaker() as session:
        await add_tenant(session, "mitra")
        await add_service(session, "first", ["mitra"])
        _, token = await add_service(session, "second", [])
    async with client_for(make_auth_app(pg.sessionmaker)) as client:
        response = await client.get("/whoami", headers=headers(token))
    assert response.status_code == 403


async def test_the_tenant_id_is_matched_exactly(pg):
    async with pg.sessionmaker() as session:
        await add_tenant(session, "mitra")
        _, token = await add_service(session, "analytics", ["mitra"])
    async with client_for(make_auth_app(pg.sessionmaker)) as client:
        response = await client.get("/whoami", headers=headers(token, "MITRA"))
    assert response.status_code == 403


async def test_a_service_with_two_tenants_acts_for_each(pg):
    async with pg.sessionmaker() as session:
        await add_tenant(session, "mitra")
        await add_tenant(session, "katha")
        _, token = await add_service(session, "analytics", ["mitra", "katha"])
    async with client_for(make_auth_app(pg.sessionmaker)) as client:
        first = await client.get("/whoami", headers=headers(token, "mitra"))
        second = await client.get("/whoami", headers=headers(token, "katha"))
    assert (first.json()["tenant_id"], second.json()["tenant_id"]) == ("mitra", "katha")


async def test_changes_in_the_database_take_effect_on_the_next_request(pg):
    async with pg.sessionmaker() as session:
        await add_tenant(session, "mitra")
        service_id, token = await add_service(session, "analytics", ["mitra"])
    async with client_for(make_auth_app(pg.sessionmaker)) as client:
        assert (await client.get("/whoami", headers=headers(token))).status_code == 200
        async with pg.sessionmaker() as session:
            await session.execute(update(CallingService).where(CallingService.id == service_id).values(is_active=False))
            await session.commit()
        assert (await client.get("/whoami", headers=headers(token))).json() == INVALID
        async with pg.sessionmaker() as session:
            await session.execute(update(CallingService).where(CallingService.id == service_id).values(is_active=True))
            await session.execute(update(Tenant).where(Tenant.id == "mitra").values(is_active=False))
            await session.commit()
        assert (await client.get("/whoami", headers=headers(token))).status_code == 403


# ------------------------------------------------------------------ what a successful call records
async def test_success_sets_tenant_and_service_on_the_request_summary(pg):
    async with pg.sessionmaker() as session:
        await add_tenant(session, "mitra")
        service_id, token = await add_service(session, "analytics", ["mitra"])
    async with client_for(make_auth_app(pg.sessionmaker)) as client:
        response = await client.get("/summary", headers=headers(token))
    assert response.status_code == 200
    assert response.json() == {"tenant_id": "mitra", "service_id": str(service_id)}


async def test_a_failed_call_leaves_the_summary_without_caller(pg):
    app = make_auth_app(pg.sessionmaker)
    seen: list = []

    @app.middleware("http")
    async def capture(request, call_next):
        response = await call_next(request)
        seen.append(getattr(request.state, "summary", None))
        return response

    async with client_for(app) as client:
        response = await client.get("/summary", headers=headers(generate_token()))
    assert response.status_code == 401
    assert all(summary is None or (summary.tenant_id is None and summary.service_id is None) for summary in seen)


async def test_it_works_without_a_request_summary(pg):
    async with pg.sessionmaker() as session:
        await add_tenant(session, "mitra")
        _, token = await add_service(session, "analytics", ["mitra"])
    async with client_for(make_auth_app(pg.sessionmaker, with_tracing=False)) as client:
        response = await client.get("/summary", headers=headers(token))
    assert response.status_code == 200
    assert response.json() == {"summary": None}


async def test_the_context_is_a_frozen_auth_context(pg):
    async with pg.sessionmaker() as session:
        await add_tenant(session, "mitra")
        service_id, token = await add_service(session, "analytics", ["mitra"])
    app = FastAPI()
    app.state.sessionmaker = pg.sessionmaker
    captured: list[AuthContext] = []


    @app.get("/x")
    async def route(auth: Annotated[AuthContext, Depends(get_auth_context)]) -> dict:
        captured.append(auth)
        return {}

    async with client_for(app) as client:
        await client.get("/x", headers=headers(token))
    assert captured == [AuthContext(service_id=service_id, service_name="analytics", tenant_id="mitra")]
    with pytest.raises(AttributeError):
        captured[0].tenant_id = "other"  # type: ignore[misc]


async def test_the_request_does_not_keep_a_database_connection_after_auth(pg):
    """The route can wait for a provider for a long time: the pool must have no connection checked out while it runs."""
    async with pg.sessionmaker() as session:
        await add_tenant(session, "mitra")
        _, token = await add_service(session, "analytics", ["mitra"])
    app = make_auth_app(pg.sessionmaker)
    checked_out: list[int] = []


    @app.get("/pool")
    async def pool_state(auth: Annotated[AuthContext, Depends(get_auth_context)]) -> dict:
        checked_out.append(pg.engine.pool.checkedout())
        return {}

    async with client_for(app) as client:
        response = await client.get("/pool", headers=headers(token))
    assert response.status_code == 200
    assert checked_out == [0]


# ------------------------------------------------------------------ secrets never leave
async def test_no_response_contains_the_token_or_its_hash(pg):
    async with pg.sessionmaker() as session:
        await add_tenant(session, "mitra")
        await add_tenant(session, "closed", active=False)
        _, token = await add_service(session, "analytics", ["mitra", "closed"])
        _, inactive_token = await add_service(session, "retired", ["mitra"], active=False)
    cases = [
        headers(token),
        headers(token, "closed"),
        headers(token, "nowhere"),
        headers(token, None),
        headers(inactive_token),
        {"Authorization": f"Bearer {token} extra"},
        {"Authorization": f"Basic {token}"},
    ]
    async with client_for(make_auth_app(pg.sessionmaker)) as client:
        for request_headers in cases:
            response = await client.get("/whoami", headers=request_headers)
            for secret in (token, hash_token(token), inactive_token, hash_token(inactive_token)):
                assert secret not in response.text
                assert secret not in str(response.headers)


async def test_the_token_is_never_written_to_the_logs(pg, caplog):
    async with pg.sessionmaker() as session:
        await add_tenant(session, "mitra")
        _, token = await add_service(session, "analytics", ["mitra"])
    caplog.set_level("DEBUG")
    async with client_for(make_auth_app(pg.sessionmaker)) as client:
        await client.get("/whoami", headers=headers(token))
        await client.get("/whoami", headers=headers(token, "nowhere"))
    assert token not in caplog.text
    assert hash_token(token) not in caplog.text


async def test_the_stored_value_is_the_hash_not_the_token(pg):
    async with pg.sessionmaker() as session:
        await add_tenant(session, "mitra")
        _, token = await add_service(session, "analytics", ["mitra"])
    async with pg.sessionmaker() as session:
        stored = (await session.execute(select(CallingService.bearer_token_hash))).scalar_one()
    assert stored == hash_token(token)
    assert stored != token
