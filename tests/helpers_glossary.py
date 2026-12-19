"""Helpers of the glossary tests: tenants, an app whose caller tenant comes from a header, a client, and entry payloads."""
from __future__ import annotations

import uuid
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI, Request
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from tests.conftest import make_settings
from translation_service.auth import AuthContext, get_auth_context
from translation_service.config import Settings
from translation_service.db.models import Tenant
from translation_service.main import create_app

TENANT_HEADER = "X-Test-Tenant"
FARMING = "ವ್ಯವಸಾಯ"                                    # the Kannada word for farming: the glossary's first entry
SERVICE_ID = uuid.UUID("00000000-0000-0000-0000-0000000000aa")


async def add_tenants(sessionmaker: async_sessionmaker[AsyncSession], *tenant_ids: str) -> None:
    async with sessionmaker() as session:
        session.add_all([Tenant(id=tenant_id, name=tenant_id) for tenant_id in tenant_ids])
        await session.commit()


def build_app(sessionmaker: async_sessionmaker[AsyncSession], settings: Settings | None = None, glossary_applier=None) -> FastAPI:
    """The real app on the scratch database; the caller's tenant is whatever the X-Test-Tenant header says (no auth tables needed)."""
    app = create_app(settings if settings is not None else make_settings(), sessionmaker=sessionmaker, glossary_applier=glossary_applier)

    def auth(request: Request) -> AuthContext:
        return AuthContext(service_id=SERVICE_ID, service_name="test-service", tenant_id=request.headers[TENANT_HEADER])

    app.dependency_overrides[get_auth_context] = auth
    return app


@asynccontextmanager
async def client_for(app: FastAPI, tenant_id: str = "t1"):
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test", headers={TENANT_HEADER: tenant_id}) as client:
        yield client


def entry_payload(**overrides) -> dict:
    payload = dict(english_term="farming", language="kn", native_term=FARMING, also_ok=["agriculture", "cultivation"],
                   wrong_english=["business"], note="Bhashini returns business")
    payload.update(overrides)
    return payload


async def create_entry(client: httpx.AsyncClient, status: str = "draft", **overrides) -> dict:
    """Create through the API and, for any status other than draft, walk it there with allowed transitions."""
    response = await client.post("/v1/glossary/entries", json=entry_payload(**overrides))
    assert response.status_code == 201, response.text
    entry = response.json()
    path = {"draft": [], "ready": ["ready"], "rejected": ["rejected"]}[status]
    for step in path:
        patched = await client.patch(f"/v1/glossary/entries/{entry['id']}", json={"status": step})
        assert patched.status_code == 200, patched.text
        entry = patched.json()
    return entry
