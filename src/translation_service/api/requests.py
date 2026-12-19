"""GET /v1/requests/{request_id}: what happened to one call (the request_log row; it holds metadata only, never text)."""
from __future__ import annotations

import datetime as dt
import re
import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from translation_service.auth import AuthContext, get_auth_context
from translation_service.db.models import RequestLog
from translation_service.db.session import get_session
from translation_service.tracing import summary_of

router = APIRouter(prefix="/v1", tags=["requests"])

NOT_FOUND_DETAIL = "Request not found."
# what new_request_id() produces is "req_" plus 26 characters; the pattern is wider so that a change of format does not break old ids
REQUEST_ID_PATTERN = re.compile(r"[A-Za-z0-9_-]{1,64}")


class RequestLogEntry(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    request_id: str
    caller_trace_id: str | None
    tenant_id: str
    service_id: uuid.UUID
    endpoint: str
    provider: str | None
    model: str | None
    source_language: str | None
    target_language: str | None
    items: int
    chars: int
    failed_items: int
    http_status: int
    error_kind: str | None
    latency_ms: int
    created_at: dt.datetime


@router.get(
    "/requests/{request_id}", response_model=RequestLogEntry, summary="What happened to one call",
    responses={404: {"description": "Unknown request id, or a request of another tenant"}},
)
async def get_request(
    request_id: str, request: Request,
    auth: Annotated[AuthContext, Depends(get_auth_context)], session: Annotated[AsyncSession, Depends(get_session)],
) -> RequestLog:
    """A request of another tenant, an unknown id and an id that cannot be one (a NUL character, 200 characters, unicode) are the same
    404, so ids cannot be probed across tenants and a malformed id never reaches the database."""
    summary = summary_of(request)
    summary.tenant_id = auth.tenant_id
    summary.service_id = str(auth.service_id)
    if REQUEST_ID_PATTERN.fullmatch(request_id) is None:
        raise HTTPException(status_code=404, detail=NOT_FOUND_DETAIL)
    row = (await session.execute(
        select(RequestLog).where(RequestLog.request_id == request_id, RequestLog.tenant_id == auth.tenant_id))).scalar_one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail=NOT_FOUND_DETAIL)
    return row
