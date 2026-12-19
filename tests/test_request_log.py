from __future__ import annotations

import asyncio
import datetime as dt

import pytest
from fastapi import Request
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError

from tests.conftest import make_settings
from tests.helpers_ops import SERVICE_ID, FakeRegistry, FakeSessionmaker, capture_logs, client_for, finished_summary
from translation_service import tracing
from translation_service.db.models import RequestLog
from translation_service.main import create_app
from translation_service.request_log import MAX_CALLER_TRACE_ID_CHARS, build_row, purge_older_than, record_request
from translation_service.tracing import summary_of


async def rows(db) -> list[RequestLog]:
    async with db.sessionmaker() as session:
        return list((await session.execute(select(RequestLog).order_by(RequestLog.request_id))).scalars())


# ---------------------------------------------------------------- building the row (no database)
def test_build_row_copies_the_summary_and_the_outcome():
    row = build_row(finished_summary(), request_id="req_1", http_status=200, latency_ms=17)
    assert (row.request_id, row.http_status, row.latency_ms) == ("req_1", 200, 17)
    assert (row.tenant_id, row.service_id, row.endpoint) == ("tenant-a", SERVICE_ID, "POST /v1/translate")
    assert (row.provider, row.model, row.source_language, row.target_language) == ("bhashini", "m1", "kn", "en")
    assert (row.items, row.chars, row.failed_items, row.error_kind, row.caller_trace_id) == (3, 42, 1, "service", "wf-1")


def test_build_row_truncates_a_long_caller_trace_id_defensively():
    row = build_row(finished_summary(caller_trace_id="z" * 500), request_id="r", http_status=200, latency_ms=1)
    assert row.caller_trace_id == "z" * MAX_CALLER_TRACE_ID_CHARS


def test_build_row_keeps_a_missing_caller_trace_id_as_null():
    assert build_row(finished_summary(caller_trace_id=None), request_id="r", http_status=200, latency_ms=1).caller_trace_id is None


def test_build_row_accepts_a_uuid_object_as_the_service_id():
    row = build_row(finished_summary(service_id=SERVICE_ID), request_id="r", http_status=200, latency_ms=1)
    assert row.service_id == SERVICE_ID


@pytest.mark.parametrize("missing", [{"tenant_id": None}, {"service_id": None}])
def test_build_row_refuses_a_call_without_tenant_or_service(missing):
    with pytest.raises(ValueError):
        build_row(finished_summary(**missing), request_id="r", http_status=200, latency_ms=1)


async def test_a_failing_purge_days_value_is_refused_before_touching_the_database():
    with pytest.raises(ValueError):
        await purge_older_than(FakeSessionmaker(), 0)


# ---------------------------------------------------------------- the real table
async def test_record_request_inserts_one_row(pg):
    await record_request(pg.sessionmaker, finished_summary(), request_id="req_a", http_status=200, latency_ms=12)
    (row,) = await rows(pg)
    assert (row.request_id, row.tenant_id, row.service_id, row.http_status, row.latency_ms) == ("req_a", "tenant-a", SERVICE_ID, 200, 12)
    assert (row.items, row.chars, row.failed_items, row.error_kind) == (3, 42, 1, "service")
    assert row.created_at is not None


async def test_record_request_stores_a_truncated_caller_trace_id(pg):
    await record_request(pg.sessionmaker, finished_summary(caller_trace_id="q" * 999), request_id="req_a", http_status=200, latency_ms=1)
    assert (await rows(pg))[0].caller_trace_id == "q" * 200


async def test_a_duplicate_request_id_raises_and_leaves_the_first_row(pg):
    await record_request(pg.sessionmaker, finished_summary(), request_id="req_a", http_status=200, latency_ms=1)
    with pytest.raises(IntegrityError):
        await record_request(pg.sessionmaker, finished_summary(items=9), request_id="req_a", http_status=200, latency_ms=1)
    (row,) = await rows(pg)
    assert row.items == 3


async def _insert_aged(db, request_id: str, days_old: float) -> None:
    await record_request(db.sessionmaker, finished_summary(), request_id=request_id, http_status=200, latency_ms=1)
    async with db.sessionmaker() as session:
        created = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days_old)
        await session.execute(update(RequestLog).where(RequestLog.request_id == request_id).values(created_at=created))
        await session.commit()


async def test_purge_deletes_only_rows_older_than_the_cutoff(pg):
    await _insert_aged(pg, "req_ancient", 200)
    await _insert_aged(pg, "req_old", 91)
    await _insert_aged(pg, "req_edge", 89)
    await _insert_aged(pg, "req_new", 0)
    deleted = await purge_older_than(pg.sessionmaker, 90)
    assert deleted == 2
    assert [row.request_id for row in await rows(pg)] == ["req_edge", "req_new"]


async def test_purge_on_an_empty_table_deletes_nothing(pg):
    assert await purge_older_than(pg.sessionmaker, 30) == 0


async def test_purge_honours_the_number_of_days_it_is_given(pg):
    await _insert_aged(pg, "req_5d", 5)
    await _insert_aged(pg, "req_1d", 1)
    assert await purge_older_than(pg.sessionmaker, 3) == 1
    assert [row.request_id for row in await rows(pg)] == ["req_1d"]


# ---------------------------------------------------------------- the middleware writes the row
def app_that_logs(settings, sessionmaker):
    app = create_app(settings, sessionmaker=sessionmaker, registry=FakeRegistry())

    @app.get("/probe")
    async def probe(request: Request):
        summary = summary_of(request)
        summary.tenant_id = "tenant-a"
        summary.service_id = str(SERVICE_ID)
        summary.items = 2
        summary.chars = 10
        return {"ok": True}

    @app.get("/anonymous")
    async def anonymous():
        return {"ok": True}

    return app


async def test_a_finished_request_writes_its_row_with_the_status_and_latency(pg):
    app = app_that_logs(make_settings(REQUEST_LOG_DB=True), pg.sessionmaker)
    async with client_for(app) as client:
        response = await client.get("/probe", headers={"X-Request-ID": "wf-77"})
    (row,) = await rows(pg)
    assert row.request_id == response.headers["X-Request-ID"]
    assert (row.http_status, row.endpoint, row.items, row.chars, row.caller_trace_id) == (200, "GET /probe", 2, 10, "wf-77")
    assert row.latency_ms >= 0


async def test_no_row_when_the_database_switch_is_off(pg):
    app = app_that_logs(make_settings(REQUEST_LOG_DB=False), pg.sessionmaker)
    async with client_for(app) as client:
        await client.get("/probe")
    assert await rows(pg) == []


async def test_no_row_for_a_call_without_tenant_and_service(pg):
    app = app_that_logs(make_settings(REQUEST_LOG_DB=True), pg.sessionmaker)
    async with client_for(app) as client:
        await client.get("/anonymous")
        await client.get("/health")
    assert await rows(pg) == []


async def test_a_failed_row_write_does_not_break_the_response_and_is_logged_as_a_warning(pg):
    app = app_that_logs(make_settings(REQUEST_LOG_DB=True), pg.sessionmaker)

    class ExplodingSession:
        async def __aenter__(self):
            raise ConnectionRefusedError("postgresql://user:hunter2@db/prod")

        async def __aexit__(self, *exc_info):
            return None

    app.state.sessionmaker = lambda: ExplodingSession()
    capture = capture_logs()
    async with client_for(app) as client:
        response = await client.get("/probe")
    assert response.status_code == 200
    assert response.json() == {"ok": True}
    (warning,) = capture.events("request_log_write_failed")
    assert warning["exception_class"] == "ConnectionRefusedError"
    assert warning["level"] == "warning"
    assert warning["request_id"] == response.headers["X-Request-ID"]
    assert "hunter2" not in capture.raw()
    assert len(capture.events("request")) == 1


async def test_a_500_is_recorded_with_its_status(pg):
    app = app_that_logs(make_settings(REQUEST_LOG_DB=True), pg.sessionmaker)

    @app.get("/explode")
    async def explode(request: Request):
        summary_of(request).tenant_id = "tenant-a"
        summary_of(request).service_id = str(SERVICE_ID)
        raise RuntimeError("x")

    async with client_for(app) as client:
        response = await client.get("/explode")
    assert response.status_code == 500
    (row,) = await rows(pg)
    assert row.http_status == 500


async def test_the_table_stays_empty_of_text_columns(pg):
    async with pg.sessionmaker() as session:
        count = (await session.execute(select(func.count()).select_from(RequestLog))).scalar_one()
    assert count == 0
    assert {column.name for column in RequestLog.__table__.columns} >= {"request_id", "tenant_id", "http_status", "latency_ms"}
    assert not {"text", "body", "payload", "texts"} & {column.name for column in RequestLog.__table__.columns}


class SlowSession:
    """A session whose commit never finishes in time."""
    def add(self, row) -> None:
        return None

    async def commit(self) -> None:
        await asyncio.sleep(30)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return None


async def test_a_row_write_that_hangs_is_cut_off_and_logged_without_delaying_the_answer(monkeypatch):
    monkeypatch.setattr(tracing, "REQUEST_LOG_WRITE_TIMEOUT_SECONDS", 0.05)
    app = app_that_logs(make_settings(REQUEST_LOG_DB=True), FakeSessionmaker())
    app.state.sessionmaker = lambda: SlowSession()
    capture = capture_logs()
    async with client_for(app) as client:
        response = await asyncio.wait_for(client.get("/probe"), timeout=5)
    assert response.status_code == 200
    (warning,) = capture.events("request_log_write_failed")
    assert warning["exception_class"] == "TimeoutError"
    assert warning["request_id"] == response.headers["X-Request-ID"]
