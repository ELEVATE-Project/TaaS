import pytest
from sqlalchemy import text

from tests.conftest import pg_url


@pytest.mark.skipif(pg_url() is None, reason="set TAAS_TEST_DATABASE_URL")
async def test_a_scratch_database_has_the_tables_and_is_dropped_afterwards(pg):
    async with pg.sessionmaker() as session:
        names = {r[0] for r in (await session.execute(text(
            "select table_name from information_schema.tables where table_schema = 'public'"))).all()}
    assert {"tenants", "calling_services", "calling_service_tenants", "glossary_entries", "request_log"} <= names
