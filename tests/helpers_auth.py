"""Helpers of the auth, migration and add_service tests: seed data, a tiny app with the real auth dependency, and the script as a module."""
from __future__ import annotations

import contextlib
import importlib.util
import sys
import uuid
from collections.abc import AsyncIterator, Sequence
from pathlib import Path
from types import ModuleType
from typing import Annotated

from fastapi import Depends, FastAPI, Request
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from starlette.middleware.base import BaseHTTPMiddleware

from tests.pg_helpers import ScratchDb, admin_url
from translation_service.auth import AuthContext, generate_token, get_auth_context, hash_token
from translation_service.db.models import CallingService, CallingServiceTenant, Tenant
from translation_service.tracing import RequestSummary

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SCRIPT_PATH = PROJECT_ROOT / "scripts" / "add_service.py"
ALEMBIC_INI = PROJECT_ROOT / "alembic.ini"


def load_add_service() -> ModuleType:
    """scripts/add_service.py is a plain script, not a package module: load it by path (once) so the tests call its functions directly."""
    name = "add_service_script"
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module      # dataclasses look their module up here
    spec.loader.exec_module(module)
    return module


async def add_tenant(session: AsyncSession, tenant_id: str, active: bool = True) -> None:
    session.add(Tenant(id=tenant_id, name=f"Tenant {tenant_id}", is_active=active))
    await session.commit()


async def add_service(session: AsyncSession, name: str, tenants: Sequence[str] = (), active: bool = True) -> tuple[uuid.UUID, str]:
    """A calling service with the given grants. Returns (id, token). The tenants must exist."""
    token = generate_token()
    service = CallingService(id=uuid.uuid4(), name=name, bearer_token_hash=hash_token(token), is_active=active)
    session.add(service)
    await session.flush()
    session.add_all(CallingServiceTenant(service_id=service.id, tenant_id=tenant_id) for tenant_id in tenants)
    await session.commit()
    return service.id, token


class SummaryMiddleware(BaseHTTPMiddleware):
    """What the tracing middleware does for auth: put a RequestSummary on the request (the logging module owns the full middleware)."""

    async def dispatch(self, request: Request, call_next):
        request.state.summary = RequestSummary()
        return await call_next(request)


def make_auth_app(sessionmaker: async_sessionmaker[AsyncSession], with_tracing: bool = True) -> FastAPI:
    """A tiny app: the real get_auth_context over a real sessionmaker, one route that shows the context and one that shows the summary."""
    app = FastAPI()
    app.state.sessionmaker = sessionmaker
    if with_tracing:
        app.add_middleware(SummaryMiddleware)

    @app.get("/whoami")
    async def whoami(auth: Annotated[AuthContext, Depends(get_auth_context)]) -> dict:
        return {"service_id": str(auth.service_id), "service_name": auth.service_name, "tenant_id": auth.tenant_id}

    @app.get("/summary")
    async def summary(request: Request, auth: Annotated[AuthContext, Depends(get_auth_context)]) -> dict:
        found = getattr(request.state, "summary", None)
        return {"tenant_id": found.tenant_id, "service_id": found.service_id} if found is not None else {"summary": None}

    return app


def sqlalchemy_url_for_ini(url: str) -> str:
    """A URL as the ini file wants it: '%' is the interpolation character there."""
    return url.replace("%", "%%")


@contextlib.asynccontextmanager
async def empty_database() -> AsyncIterator[ScratchDb]:
    """A scratch database that is empty for certain. pg_helpers.scratch_database copies template1, and a template1 that somebody
    filled (the development machine's has the tables of another project) would put foreign tables into a migration test."""
    admin = admin_url()
    if admin is None:
        raise RuntimeError("TAAS_TEST_DATABASE_URL is not set")
    name = "taas_t_" + uuid.uuid4().hex[:10]
    base = make_url(admin)
    admin_engine = create_async_engine(base, isolation_level="AUTOCOMMIT")
    async with admin_engine.connect() as connection:
        await connection.execute(text(f'CREATE DATABASE "{name}" TEMPLATE template0'))
    url = base.set(database=name)
    engine = create_async_engine(url)
    try:
        yield ScratchDb(url=url.render_as_string(hide_password=False), engine=engine,
                        sessionmaker=async_sessionmaker(engine, expire_on_commit=False))
    finally:
        await engine.dispose()
        async with admin_engine.connect() as connection:
            await connection.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        await admin_engine.dispose()
