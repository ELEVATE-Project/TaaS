"""The initial Alembic migration: up and down on a clean scratch database, and it builds exactly the schema that the models describe."""
from __future__ import annotations

import argparse
import asyncio
import io
from pathlib import Path

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import inspect, text
from sqlalchemy.exc import DBAPIError, IntegrityError

from tests.conftest import requires_pg
from tests.helpers_auth import ALEMBIC_INI, empty_database, sqlalchemy_url_for_ini
from translation_service.db.models import Base

TABLES = {"tenants", "calling_services", "calling_service_tenants", "glossary_entries", "request_log"}


def alembic_config(url: str | None = None, x_url: str | None = None) -> Config:
    config = Config(str(ALEMBIC_INI))
    config.attributes["configure_logger"] = False
    if url is not None:
        config.set_main_option("sqlalchemy.url", sqlalchemy_url_for_ini(url))
    if x_url is not None:
        config.cmd_opts = argparse.Namespace(x=[f"url={x_url}"])
    return config


async def run_alembic(action, config: Config, *args, **kwargs) -> None:
    """Alembic's async env.py starts its own event loop, so it must run in a thread when the test already has one."""
    await asyncio.to_thread(action, config, *args, **kwargs)


def schema_snapshot(connection) -> dict:
    """Everything the inspector reports about the user tables, in a form that two databases can be compared with."""
    inspector = inspect(connection)
    snapshot: dict = {}
    for table in sorted(set(inspector.get_table_names()) - {"alembic_version"}):
        snapshot[table] = {
            "columns": [(c["name"], str(c["type"]), c["nullable"], c["default"]) for c in inspector.get_columns(table)],
            "primary_key": inspector.get_pk_constraint(table)["constrained_columns"],
            "unique": sorted((u["name"], tuple(u["column_names"])) for u in inspector.get_unique_constraints(table)),
            "foreign_keys": sorted(
                (tuple(f["constrained_columns"]), f["referred_table"], tuple(f["referred_columns"]), str(f.get("options")))
                for f in inspector.get_foreign_keys(table)),
            "checks": sorted((c["name"], c["sqltext"]) for c in inspector.get_check_constraints(table)),
            "indexes": sorted(
                (i["name"], bool(i["unique"]), tuple(i["column_names"]), tuple(i.get("expressions") or ()))
                for i in inspector.get_indexes(table)),
        }
    return snapshot


async def table_names(engine) -> set[str]:
    async with engine.connect() as connection:
        return set(await connection.run_sync(lambda c: inspect(c).get_table_names()))


# ------------------------------------------------------------------ the revision files
def test_the_revisions_form_one_line_and_0002_is_the_head():
    script = ScriptDirectory.from_config(alembic_config())
    assert [revision.revision for revision in script.walk_revisions()] == ["0002", "0001"]
    assert script.get_heads() == ["0002"]


def test_the_ini_points_at_the_migrations_inside_the_package():
    script = ScriptDirectory.from_config(alembic_config())
    assert Path(script.dir).as_posix().endswith("src/translation_service/db/migrations")
    assert Path(script.dir, "env.py").is_file()


# ------------------------------------------------------------------ up and down
@requires_pg
async def test_upgrade_creates_the_five_tables_and_downgrade_removes_them():
    async with empty_database() as db:
        config = alembic_config(db.url)
        assert await table_names(db.engine) == set()
        await run_alembic(command.upgrade, config, "head")
        assert await table_names(db.engine) == TABLES | {"alembic_version"}
        await run_alembic(command.downgrade, config, "base")
        assert await table_names(db.engine) == {"alembic_version"}


@requires_pg
async def test_upgrade_after_downgrade_works_again():
    async with empty_database() as db:
        config = alembic_config(db.url)
        await run_alembic(command.upgrade, config, "head")
        await run_alembic(command.downgrade, config, "base")
        await run_alembic(command.upgrade, config, "head")
        assert await table_names(db.engine) == TABLES | {"alembic_version"}


@requires_pg
async def test_upgrade_is_idempotent_at_head():
    async with empty_database() as db:
        config = alembic_config(db.url)
        await run_alembic(command.upgrade, config, "head")
        await run_alembic(command.upgrade, config, "head")
        async with db.engine.connect() as connection:
            version = (await connection.execute(text("SELECT version_num FROM alembic_version"))).scalar_one()
        assert version == "0002"


@requires_pg
async def test_downgrade_removes_the_indexes_too():
    async with empty_database() as db:
        config = alembic_config(db.url)
        await run_alembic(command.upgrade, config, "head")
        await run_alembic(command.downgrade, config, "base")
        async with db.engine.connect() as connection:
            left = (await connection.execute(text("SELECT indexname FROM pg_indexes WHERE schemaname = 'public'"))).scalars().all()
        assert list(left) == ["alembic_version_pkc"]


# ------------------------------------------------------------------ where the URL comes from
@requires_pg
async def test_the_url_comes_from_database_url_when_nothing_overrides_it(monkeypatch):
    async with empty_database() as db:
        monkeypatch.setenv("DATABASE_URL", db.url)
        await run_alembic(command.upgrade, alembic_config(), "head")
        assert TABLES <= await table_names(db.engine)


@requires_pg
async def test_the_x_url_argument_wins_over_database_url(monkeypatch):
    async with empty_database() as target, empty_database() as other:
        monkeypatch.setenv("DATABASE_URL", other.url)
        await run_alembic(command.upgrade, alembic_config(x_url=target.url), "head")
        assert TABLES <= await table_names(target.engine)
        assert await table_names(other.engine) == set()


@requires_pg
async def test_the_ini_url_wins_over_database_url(monkeypatch):
    async with empty_database() as target, empty_database() as other:
        monkeypatch.setenv("DATABASE_URL", other.url)
        await run_alembic(command.upgrade, alembic_config(target.url), "head")
        assert TABLES <= await table_names(target.engine)
        assert await table_names(other.engine) == set()


async def test_without_any_url_the_error_names_the_variable(monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    with pytest.raises(RuntimeError, match="DATABASE_URL is not set"):
        await run_alembic(command.upgrade, alembic_config(), "head")


async def test_a_blank_database_url_is_treated_as_not_set(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "   ")
    with pytest.raises(RuntimeError, match="DATABASE_URL is not set"):
        await run_alembic(command.upgrade, alembic_config(), "head")


def test_offline_mode_emits_sql_without_touching_a_database(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://nobody@localhost:1/none")
    config = alembic_config()
    config.output_buffer = io.StringIO()
    command.upgrade(config, "head", sql=True)
    sql = config.output_buffer.getvalue()
    for table in TABLES:
        assert f"CREATE TABLE {table}" in sql
    assert "CREATE UNIQUE INDEX uq_glossary_entry" in sql
    assert "lower(english_term)" in sql


# ------------------------------------------------------------------ the migrated schema equals the models
@requires_pg
async def test_the_migrated_schema_equals_the_schema_built_from_the_models():
    async with empty_database() as migrated, empty_database() as from_models:
        async with from_models.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        await run_alembic(command.upgrade, alembic_config(migrated.url), "head")
        async with migrated.engine.connect() as connection:
            migrated_schema = await connection.run_sync(schema_snapshot)
        async with from_models.engine.connect() as connection:
            model_schema = await connection.run_sync(schema_snapshot)
    assert set(migrated_schema) == TABLES
    assert migrated_schema == model_schema


@requires_pg
async def test_the_migrated_tables_and_columns_match_base_metadata():
    async with empty_database() as db:
        await run_alembic(command.upgrade, alembic_config(db.url), "head")
        async with db.engine.connect() as connection:
            def columns(sync_connection) -> dict[str, set[str]]:
                inspector = inspect(sync_connection)
                return {table: {c["name"] for c in inspector.get_columns(table)} for table in TABLES}
            found = await connection.run_sync(columns)
    assert found == {name: {column.name for column in table.columns} for name, table in Base.metadata.tables.items()}


@requires_pg
async def test_alembic_autogenerate_finds_no_difference_from_the_models():
    async with empty_database() as db:
        await run_alembic(command.upgrade, alembic_config(db.url), "head")
        async with db.engine.connect() as connection:
            def diff(sync_connection):
                return compare_metadata(MigrationContext.configure(sync_connection), Base.metadata)
            assert await connection.run_sync(diff) == []


# ------------------------------------------------------------------ behaviour of the migrated tables
@requires_pg
async def test_server_defaults_fill_the_columns_the_models_leave_to_the_database():
    async with empty_database() as db:
        await run_alembic(command.upgrade, alembic_config(db.url), "head")
        async with db.engine.begin() as connection:
            await connection.execute(text("INSERT INTO tenants (id, name) VALUES ('mitra', 'Mitra')"))
            await connection.execute(text("INSERT INTO calling_services (name, bearer_token_hash) VALUES ('s', repeat('a', 64))"))
            await connection.execute(text(
                "INSERT INTO glossary_entries (tenant_id, english_term, language, native_term) VALUES ('mitra', 'farming', 'kn', 'x')"))
            tenant = (await connection.execute(text("SELECT is_active, created_at IS NOT NULL FROM tenants"))).one()
            service = (await connection.execute(text("SELECT id IS NOT NULL, is_active FROM calling_services"))).one()
            entry = (await connection.execute(text(
                "SELECT status, also_ok, wrong_english, id IS NOT NULL, updated_at IS NOT NULL FROM glossary_entries"))).one()
    assert tuple(tenant) == (True, True)
    assert tuple(service) == (True, True)
    assert tuple(entry) == ("draft", [], [], True, True)


@requires_pg
async def test_the_glossary_status_check_rejects_an_unknown_status():
    async with empty_database() as db:
        await run_alembic(command.upgrade, alembic_config(db.url), "head")
        async with db.engine.begin() as connection:
            await connection.execute(text("INSERT INTO tenants (id, name) VALUES ('mitra', 'Mitra')"))
        with pytest.raises(IntegrityError, match="ck_glossary_status"):
            async with db.engine.begin() as connection:
                await connection.execute(text(
                    "INSERT INTO glossary_entries (tenant_id, english_term, language, native_term, status) "
                    "VALUES ('mitra', 'farming', 'kn', 'x', 'published')"))


@requires_pg
async def test_the_glossary_unique_index_ignores_the_case_of_the_english_term():
    async with empty_database() as db:
        await run_alembic(command.upgrade, alembic_config(db.url), "head")
        insert = text("INSERT INTO glossary_entries (tenant_id, english_term, language, native_term) VALUES ('mitra', :term, :lang, 'x')")
        async with db.engine.begin() as connection:
            await connection.execute(text("INSERT INTO tenants (id, name) VALUES ('mitra', 'Mitra')"))
            await connection.execute(insert, {"term": "Farming", "lang": "kn"})
            await connection.execute(insert, {"term": "farming", "lang": "hi"})      # another language is a different entry
        with pytest.raises(IntegrityError, match="uq_glossary_entry"):
            async with db.engine.begin() as connection:
                await connection.execute(insert, {"term": "FARMING", "lang": "kn"})


@requires_pg
async def test_a_grant_cannot_name_an_unknown_tenant_and_follows_its_service_on_delete():
    async with empty_database() as db:
        await run_alembic(command.upgrade, alembic_config(db.url), "head")
        async with db.engine.begin() as connection:
            await connection.execute(text("INSERT INTO tenants (id, name) VALUES ('mitra', 'Mitra')"))
            await connection.execute(text("INSERT INTO calling_services (id, name, bearer_token_hash) "
                                          "VALUES ('00000000-0000-0000-0000-000000000009', 's', repeat('b', 64))"))
            await connection.execute(text("INSERT INTO calling_service_tenants VALUES ('00000000-0000-0000-0000-000000000009', 'mitra')"))
        with pytest.raises(DBAPIError):
            async with db.engine.begin() as connection:
                await connection.execute(text(
                    "INSERT INTO calling_service_tenants VALUES ('00000000-0000-0000-0000-000000000009', 'nope')"))
        async with db.engine.begin() as connection:
            await connection.execute(text("DELETE FROM calling_services"))
            remaining = (await connection.execute(text("SELECT count(*) FROM calling_service_tenants"))).scalar_one()
        assert remaining == 0
