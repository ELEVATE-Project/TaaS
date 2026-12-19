from __future__ import annotations

import pytest

from tests.conftest import make_settings, pg_url
from tests.helpers_ops import FakeRegistry, FakeSessionmaker, capture_logs, client_for, database_down_error
from tests.pg_helpers import scratch_database
from translation_service import __version__
from translation_service.api import health
from translation_service.main import create_app


@pytest.fixture
async def pg_unmigrated():
    """A scratch database that exists but has no tables (alembic has not run)."""
    if pg_url() is None:
        pytest.skip("set TAAS_TEST_DATABASE_URL to run the Postgres tests")
    async with scratch_database(create_tables=False) as db:
        yield db


def app_with(sessionmaker, registry):
    return create_app(make_settings(), sessionmaker=sessionmaker, registry=registry)


async def call(app, path):
    async with client_for(app) as client:
        return await client.get(path)


async def test_health_is_always_ok_without_auth_and_without_a_database():
    response = await call(app_with(FakeSessionmaker(error=database_down_error()), FakeRegistry(())), "/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "version": __version__}
    assert response.headers["X-Request-ID"].startswith("req_")


async def test_ready_is_200_when_the_database_answers_and_a_provider_exists():
    sessionmaker = FakeSessionmaker()
    response = await call(app_with(sessionmaker, FakeRegistry(("bhashini", "google"))), "/ready")
    assert response.status_code == 200
    assert response.json() == {"status": "ready", "checks": {"database": "ok", "providers": ["bhashini", "google"]}}
    assert sessionmaker.calls == ["session"]


async def test_ready_is_503_when_the_database_is_down_and_says_only_unavailable():
    app = app_with(FakeSessionmaker(error=database_down_error()), FakeRegistry())
    capture = capture_logs()                    # after create_app, which configures logging itself
    response = await call(app, "/ready")
    assert response.status_code == 503
    assert response.json() == {"status": "not_ready", "checks": {"database": "unavailable", "providers": ["bhashini"]}}
    for leaked in ("hunter2", "db.internal", "postgresql://", "refused", "OperationalError"):
        assert leaked not in response.text
    assert "hunter2" not in capture.raw()
    assert capture.events("readiness_check_failed")[0]["exception_class"] == "OperationalError"


async def test_ready_is_503_when_there_is_no_sessionmaker():
    app = app_with(FakeSessionmaker(), FakeRegistry())
    app.state.sessionmaker = None
    response = await call(app, "/ready")
    assert response.status_code == 503
    assert response.json()["checks"]["database"] == "unavailable"


async def test_ready_is_503_when_no_provider_is_configured():
    response = await call(app_with(FakeSessionmaker(), FakeRegistry(())), "/ready")
    assert response.status_code == 503
    assert response.json() == {"status": "not_ready", "checks": {"database": "ok", "providers": "unavailable"}}


async def test_ready_reports_both_failures_at_once():
    response = await call(app_with(FakeSessionmaker(error=database_down_error()), FakeRegistry(())), "/ready")
    assert response.status_code == 503
    assert response.json()["checks"] == {"database": "unavailable", "providers": "unavailable"}


async def test_a_slow_database_is_cut_off_by_the_timeout(monkeypatch):
    monkeypatch.setattr(health, "READY_DATABASE_TIMEOUT_SECONDS", 0.05)
    response = await call(app_with(FakeSessionmaker(delay=5), FakeRegistry()), "/ready")
    assert response.status_code == 503
    assert response.json()["checks"]["database"] == "unavailable"


@pytest.mark.parametrize("path", ["/health", "/ready"])
async def test_the_probes_need_no_authorization_header(path):
    response = await call(app_with(FakeSessionmaker(), FakeRegistry()), path)
    assert response.status_code in (200, 503)
    assert response.status_code != 401


def test_the_readiness_timeout_is_three_seconds():
    assert health.READY_DATABASE_TIMEOUT_SECONDS == 3.0


class RecordingSession:
    statements: list[str] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return None

    async def execute(self, statement):
        RecordingSession.statements.append(str(statement))


async def test_readiness_asks_for_a_table_that_exists_only_after_the_migration():
    RecordingSession.statements = []
    response = await call(app_with(lambda: RecordingSession(), FakeRegistry()), "/ready")
    assert response.status_code == 200
    assert RecordingSession.statements == ["SELECT 1 FROM calling_services LIMIT 1"]


async def test_a_reachable_database_without_the_tables_is_not_ready_and_leaks_nothing(pg_unmigrated):
    app = app_with(pg_unmigrated.sessionmaker, FakeRegistry())
    capture = capture_logs()
    response = await call(app, "/ready")
    assert response.status_code == 503
    assert response.json() == {"status": "not_ready", "checks": {"database": "unavailable", "providers": ["bhashini"]}}
    assert "calling_services" not in response.text and "relation" not in response.text
    assert capture.events("readiness_check_failed")[0]["exception_class"] == "ProgrammingError"


async def test_a_migrated_database_is_ready(pg):
    response = await call(app_with(pg.sessionmaker, FakeRegistry()), "/ready")
    assert response.status_code == 200
    assert response.json()["checks"]["database"] == "ok"
