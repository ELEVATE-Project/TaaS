"""
The request_log table: one metadata row per authenticated API call (never any text), written by the request middleware and read by
GET /v1/requests/{request_id}. A cron job runs `translation-service purge-request-log` to keep the table at REQUEST_LOG_RETENTION_DAYS.
"""
from __future__ import annotations

import datetime as dt
import uuid
from typing import TYPE_CHECKING

from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from translation_service.db.models import RequestLog

if TYPE_CHECKING:       # tracing imports this module to write the row, so the dependency is only for the type
    from translation_service.tracing import RequestSummary

MAX_CALLER_TRACE_ID_CHARS = 200


def _service_uuid(value: str | uuid.UUID) -> uuid.UUID:
    return value if isinstance(value, uuid.UUID) else uuid.UUID(value)


def build_row(summary: RequestSummary, *, request_id: str, http_status: int, latency_ms: int) -> RequestLog:
    """The row of one finished request. Needs a tenant and a calling service: calls that never got that far are only logged."""
    if summary.tenant_id is None or summary.service_id is None:
        raise ValueError("a request_log row needs tenant_id and service_id")
    trace_id = summary.caller_trace_id
    return RequestLog(
        request_id=request_id,
        caller_trace_id=None if trace_id is None else trace_id[:MAX_CALLER_TRACE_ID_CHARS],
        tenant_id=summary.tenant_id,
        service_id=_service_uuid(summary.service_id),
        endpoint=summary.endpoint,
        provider=summary.provider,
        model=summary.model,
        source_language=summary.source_language,
        target_language=summary.target_language,
        items=summary.items,
        chars=summary.chars,
        failed_items=summary.failed_items,
        http_status=http_status,
        error_kind=summary.error_kind,
        latency_ms=latency_ms,
    )


async def record_request(
    sessionmaker: async_sessionmaker[AsyncSession], summary: RequestSummary, *, request_id: str, http_status: int, latency_ms: int,
) -> None:
    """Insert the row. Raises on any database problem: the middleware decides that a failed write must not fail the response."""
    row = build_row(summary, request_id=request_id, http_status=http_status, latency_ms=latency_ms)
    async with sessionmaker() as session:
        session.add(row)
        await session.commit()


async def purge_older_than(sessionmaker: async_sessionmaker[AsyncSession], days: int) -> int:
    """Delete the rows created more than `days` days ago and return how many. `days` below 1 is refused so a typo cannot empty the table."""
    if days < 1:
        raise ValueError(f"days must be at least 1, got {days}")
    cutoff = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days)
    async with sessionmaker() as session:
        result = await session.execute(delete(RequestLog).where(RequestLog.created_at < cutoff))
        await session.commit()
        return result.rowcount
