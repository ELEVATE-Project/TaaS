"""Liveness and readiness. Both are open (no auth) for an orchestrator; a failed check is only ever reported as 'unavailable'."""
from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from sqlalchemy import text

from translation_service import __version__
from translation_service.log import get_logger

router = APIRouter(tags=["health"])
log = get_logger("translation_service.health")

READY_DATABASE_TIMEOUT_SECONDS = 3.0
UNAVAILABLE = "unavailable"
# calling_services exists only after `alembic upgrade head`, so a reachable but unmigrated database is not ready
READY_QUERY = "SELECT 1 FROM calling_services LIMIT 1"


@router.get("/health", summary="Liveness: the process is up")
async def health() -> dict[str, str]:
    return {"status": "ok", "version": __version__}


async def _select_one(sessionmaker: Any) -> None:
    async with sessionmaker() as session:
        await session.execute(text(READY_QUERY))


async def _database_ok(sessionmaker: Any) -> bool:
    """False for any failure or a timeout. The exception text is not kept: it can hold the connection string."""
    if sessionmaker is None:
        return False
    try:
        await asyncio.wait_for(_select_one(sessionmaker), timeout=READY_DATABASE_TIMEOUT_SECONDS)
    except Exception as exc:
        log.warning("readiness_check_failed", check="database", exception_class=type(exc).__name__)
        return False
    return True


@router.get("/ready", summary="Readiness: the database is reachable and migrated, and a provider is configured")
async def ready(request: Request) -> JSONResponse:
    state = request.app.state
    database_ok = await _database_ok(getattr(state, "sessionmaker", None))
    registry = getattr(state, "registry", None)
    names = () if registry is None else tuple(registry.names)
    providers_ok = len(names) > 0
    if not providers_ok:
        log.warning("readiness_check_failed", check="providers")

    checks: dict[str, Any] = {
        "database": "ok" if database_ok else UNAVAILABLE,
        "providers": list(names) if providers_ok else UNAVAILABLE,
    }
    if database_ok and providers_ok:
        return JSONResponse({"status": "ready", "checks": checks})
    return JSONResponse({"status": "not_ready", "checks": checks}, status_code=503)
