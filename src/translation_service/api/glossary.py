"""
Routes of the glossary module (plan 6.3): entries, the export in the Bhashini template format, and the export confirmation.

Every route is scoped to the tenant of the caller. An entry of another tenant answers 404, as if it did not exist.
"""
from __future__ import annotations

import datetime as dt
import functools
import uuid
from collections.abc import Awaitable, Callable
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse
from pydantic import ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from translation_service.auth import AuthContext, get_auth_context
from translation_service.db.session import get_session
from translation_service.errors import unprocessable
from translation_service.glossary.apply import DbGlossaryApplier
from translation_service.glossary.export import CSV_MEDIA_TYPE, XLSX_MEDIA_TYPE, to_csv, to_json_payload, to_xlsx
from translation_service.glossary.rules import InvalidEntry
from translation_service.glossary.service import (
    EntryConflict,
    EntryNotFound,
    ExportNotFound,
    ExportTooLarge,
    GlossaryService,
)
from translation_service.schemas import StrictModel

router = APIRouter(prefix="/v1/glossary", tags=["glossary"])

EntryStatus = Literal["draft", "ready", "sent", "accepted", "rejected"]
ExportStatus = Literal["draft", "ready", "sent", "accepted", "all"]
ExportFormat = Literal["xlsx", "csv", "json"]
MAX_OFFSET = 10_000_000                       # far beyond any real glossary, and well inside what the database accepts


# ---------------------------------------------------------------------- models
class EntryCreate(StrictModel):
    english_term: str
    language: str
    native_term: str
    also_ok: list[str] = Field(default_factory=list)
    wrong_english: list[str] = Field(default_factory=list)
    note: str | None = None


class EntryUpdate(StrictModel):
    """Only the fields that are sent change. `note` can be set to null to clear it. Term fields need a draft or rejected entry."""
    english_term: str | None = None
    language: str | None = None
    native_term: str | None = None
    also_ok: list[str] | None = None
    wrong_english: list[str] | None = None
    note: str | None = None
    status: EntryStatus | None = None


class EntryOut(StrictModel):
    model_config = ConfigDict(extra="forbid", from_attributes=True)

    id: uuid.UUID
    english_term: str
    language: str
    native_term: str
    also_ok: list[str]
    wrong_english: list[str]
    note: str | None
    status: EntryStatus
    export_id: uuid.UUID | None
    created_at: dt.datetime
    updated_at: dt.datetime
    sent_at: dt.datetime | None


class EntryPage(StrictModel):
    items: list[EntryOut]
    total: int
    limit: int
    offset: int


class ConfirmRequest(StrictModel):
    export_id: uuid.UUID


class ConfirmResponse(StrictModel):
    export_id: uuid.UUID
    confirmed: int


# ---------------------------------------------------------------------- plumbing
def _http_error(error: Exception) -> HTTPException:
    if isinstance(error, (EntryNotFound, ExportNotFound)):
        return HTTPException(status_code=404, detail=str(error))
    if isinstance(error, EntryConflict):
        return HTTPException(status_code=409, detail=str(error))
    return unprocessable(str(error))                                  # InvalidEntry and ExportTooLarge


def _answers_errors(handler: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
    """Turn the service's errors into their HTTP answers (404, 409, 422); anything else stays a 500."""
    @functools.wraps(handler)
    async def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            return await handler(*args, **kwargs)
        except (EntryNotFound, ExportNotFound, EntryConflict, InvalidEntry, ExportTooLarge) as error:
            raise _http_error(error) from None
    return wrapper


async def get_glossary_service(
    request: Request,
    auth: Annotated[AuthContext, Depends(get_auth_context)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> GlossaryService:
    settings = request.app.state.settings
    applier = request.app.state.glossary_applier
    return GlossaryService(
        session, auth.tenant_id,
        max_term_chars=settings.GLOSSARY_MAX_TERM_CHARS, export_max_rows=settings.GLOSSARY_EXPORT_MAX_ROWS,
        on_change=applier.invalidate if isinstance(applier, DbGlossaryApplier) else None)


Service = Annotated[GlossaryService, Depends(get_glossary_service)]


# ---------------------------------------------------------------------- entries
@router.post("/entries", status_code=201, response_model=EntryOut)
@_answers_errors
async def create_entry(body: EntryCreate, service: Service) -> Any:
    return await service.create(
        english_term=body.english_term, language=body.language, native_term=body.native_term,
        also_ok=body.also_ok, wrong_english=body.wrong_english, note=body.note)


@router.get("/entries", response_model=EntryPage)
@_answers_errors
async def list_entries(
    service: Service,
    status: EntryStatus | None = None,
    language: Annotated[str | None, Query(max_length=10)] = None,
    q: Annotated[str | None, Query(max_length=200)] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0, le=MAX_OFFSET)] = 0,
) -> Any:
    entries, total = await service.list(status=status, language=language, q=q, limit=limit, offset=offset)
    return EntryPage(items=[EntryOut.model_validate(e) for e in entries], total=total, limit=limit, offset=offset)


@router.get("/entries/{entry_id}", response_model=EntryOut)
@_answers_errors
async def get_entry(entry_id: uuid.UUID, service: Service) -> Any:
    return await service.get(entry_id)


@router.patch("/entries/{entry_id}", response_model=EntryOut)
@_answers_errors
async def update_entry(entry_id: uuid.UUID, body: EntryUpdate, service: Service) -> Any:
    return await service.update(entry_id, body.model_dump(exclude_unset=True))


@router.delete("/entries/{entry_id}", status_code=204)
@_answers_errors
async def delete_entry(entry_id: uuid.UUID, service: Service) -> Response:
    await service.delete(entry_id)
    return Response(status_code=204)


# ---------------------------------------------------------------------- export
@router.get("/export")
@_answers_errors
async def export_entries(
    service: Service,
    format: ExportFormat = "xlsx",
    status: ExportStatus = "ready",
) -> Response:
    """
    The entries in the Bhashini template layout. Every call writes an export id on the exported entries (header X-Export-Id, and in the
    json form); their status does not change until `POST /export/confirm` says the file reached Bhashini. The id follows the content:
    exporting unchanged entries again gives the same id, and an entry edited after an export leaves it, so only the latest content of an
    entry can be confirmed.
    """
    result = await service.export(status)
    headers = {"X-Export-Id": str(result.export_id), "Cache-Control": "no-store"}
    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%d")
    if format == "json":
        return JSONResponse(to_json_payload(str(result.export_id), result.rows), headers=headers)
    if format == "csv":
        headers["Content-Disposition"] = f'attachment; filename="bhashini-glossary-{stamp}.csv"'
        return Response(to_csv(result.rows), media_type=CSV_MEDIA_TYPE, headers=headers)
    headers["Content-Disposition"] = f'attachment; filename="bhashini-glossary-{stamp}.xlsx"'
    return Response(to_xlsx(result.rows), media_type=XLSX_MEDIA_TYPE, headers=headers)


@router.post("/export/confirm", response_model=ConfirmResponse)
@_answers_errors
async def confirm_export(body: ConfirmRequest, service: Service) -> Any:
    return ConfirmResponse(export_id=body.export_id, confirmed=await service.confirm(body.export_id))
