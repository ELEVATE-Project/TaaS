"""
Shared fixtures. Real Postgres tests are opt-in: set TAAS_TEST_DATABASE_URL (an asyncpg URL such as
postgresql+asyncpg://postgres@localhost:5432/postgres; the tests create and drop their own scratch database) and mark them `pg`.
"""
from __future__ import annotations

import os
import uuid

import pytest

from translation_service.auth import AuthContext, get_auth_context
from translation_service.config import Settings


def make_settings(**overrides) -> Settings:
    """Settings for tests: no .env file, no database needed, Bhashini enabled with a synthetic token."""
    base = dict(DATABASE_URL="postgresql+asyncpg://test:test@localhost:5432/test", BHASHINI_TOKEN="synthetic-token", REQUEST_LOG_DB=False)
    base.update(overrides)
    return Settings(_env_file=None, **base)


@pytest.fixture
def settings() -> Settings:
    return make_settings()


TEST_AUTH = AuthContext(service_id=uuid.UUID("00000000-0000-0000-0000-000000000001"), service_name="test-service", tenant_id="test-tenant")


@pytest.fixture
def override_auth():
    """`override_auth(app)` makes every route see TEST_AUTH without a database."""
    def apply(app, context: AuthContext = TEST_AUTH):
        app.dependency_overrides[get_auth_context] = lambda: context
        return app
    return apply


def pg_url() -> str | None:
    return os.environ.get("TAAS_TEST_DATABASE_URL")


requires_pg = pytest.mark.skipif(pg_url() is None, reason="set TAAS_TEST_DATABASE_URL to run the Postgres tests")


@pytest.fixture
async def pg():
    """The run's Postgres database with the tables of the models, emptied for this test (skipped without TAAS_TEST_DATABASE_URL)."""
    if pg_url() is None:
        pytest.skip("set TAAS_TEST_DATABASE_URL to run the Postgres tests")
    from tests.pg_helpers import clean_database
    async with clean_database() as db:
        yield db


def pytest_sessionfinish(session, exitstatus):
    """Drop the database that the pg fixture created for this run."""
    if pg_url() is not None:
        from tests.pg_helpers import drop_shared_database
        drop_shared_database()
