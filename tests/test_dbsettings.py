"""DATABASE_URL for the database-only programs: the environment or a .env file in the working directory, never printed."""
from __future__ import annotations

import asyncio
import importlib.util
from pathlib import Path

import pytest
from alembic import command
from sqlalchemy import inspect, select

from tests.helpers_auth import load_add_service
from tests.pg_helpers import scratch_database
from tests.test_migrations import alembic_config, run_alembic
from translation_service.db.models import Tenant
from translation_service.dbsettings import DatabaseUrlError, load_database_url

ROOT = Path(__file__).resolve().parent.parent
URL = "postgresql+asyncpg://user:hunter2@localhost:5432/db"


@pytest.fixture
def workdir(monkeypatch, tmp_path):
    """A directory with no .env of its own, and no DATABASE_URL from the machine."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    return tmp_path


# ---------------------------------------------------------------- the loader
def test_the_url_is_read_from_a_dotenv_file_in_the_working_directory(workdir):
    (workdir / ".env").write_text(f"DATABASE_URL={URL}\nBHASHINI_TOKEN=ignored\n", encoding="utf-8")
    assert load_database_url() == URL


def test_the_environment_wins_over_the_dotenv_file(workdir, monkeypatch):
    (workdir / ".env").write_text("DATABASE_URL=postgresql+asyncpg://file/db\n", encoding="utf-8")
    monkeypatch.setenv("DATABASE_URL", URL)
    assert load_database_url() == URL


def test_the_url_is_trimmed(workdir, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", f"  {URL}  ")
    assert load_database_url() == URL


@pytest.mark.parametrize("value", [None, "", "   "])
def test_a_missing_or_blank_url_says_it_is_not_set(workdir, monkeypatch, value):
    if value is not None:
        monkeypatch.setenv("DATABASE_URL", value)
    with pytest.raises(DatabaseUrlError, match="DATABASE_URL is not set"):
        load_database_url()


def test_a_wrong_scheme_is_refused_without_printing_the_value(workdir, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "mysql://user:hunter2@host/db")
    with pytest.raises(DatabaseUrlError) as caught:
        load_database_url()
    assert "postgresql+asyncpg://" in str(caught.value)
    assert "hunter2" not in str(caught.value)
    assert caught.value.__suppress_context__ is True        # the validation error, which holds the value, is not chained on


# ---------------------------------------------------------------- the programs, with the URL only in .env (run in this process,
# with the working directory moved: a short-lived child process cannot connect to some local Postgres.app setups)
def seed_module():
    spec = importlib.util.spec_from_file_location("seed_glossary_dotenv", ROOT / "scripts" / "seed_glossary.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


async def test_alembic_finds_the_url_in_a_dotenv_file(workdir):
    async with scratch_database(create_tables=False) as db:
        (workdir / ".env").write_text(f"DATABASE_URL={db.url}\n", encoding="utf-8")
        await run_alembic(command.upgrade, alembic_config(), "head")
        async with db.engine.connect() as connection:
            tables = await connection.run_sync(lambda c: set(inspect(c).get_table_names()))
        assert {"tenants", "calling_services", "request_log"} <= tables


async def test_alembic_without_any_url_fails_naming_the_variable(workdir):
    with pytest.raises(RuntimeError, match="DATABASE_URL is not set"):
        await run_alembic(command.upgrade, alembic_config(), "head")


async def test_the_url_on_the_alembic_command_line_still_wins_over_the_dotenv_file(workdir):
    async with scratch_database(create_tables=False) as db:
        (workdir / ".env").write_text("DATABASE_URL=postgresql+asyncpg://nobody@127.0.0.1:1/none\n", encoding="utf-8")
        await run_alembic(command.upgrade, alembic_config(x_url=db.url), "head")
        async with db.engine.connect() as connection:
            assert "tenants" in await connection.run_sync(lambda c: set(inspect(c).get_table_names()))


async def test_add_service_finds_the_url_in_a_dotenv_file(workdir):
    async with scratch_database() as db:
        (workdir / ".env").write_text(f"DATABASE_URL={db.url}\n", encoding="utf-8")
        code = await asyncio.to_thread(load_add_service().main, ["create-tenant", "--id", "dotenvtenant", "--name", "Dotenv"])
        assert code == 0
        async with db.sessionmaker() as session:
            assert (await session.execute(select(Tenant.id))).scalars().all() == ["dotenvtenant"]


async def test_seed_glossary_finds_the_url_in_a_dotenv_file(workdir, capsys):
    async with scratch_database() as db:
        async with db.sessionmaker() as session:
            session.add(Tenant(id="seedtenant", name="Seed"))
            await session.commit()
        (workdir / ".env").write_text(f"DATABASE_URL={db.url}\n", encoding="utf-8")
        assert await seed_module().run(["--tenant", "seedtenant"]) == 0
        assert "added entry" in capsys.readouterr().out


async def test_add_service_without_any_url_exits_2_and_names_the_variable(workdir, capsys):
    assert load_add_service().main(["list"]) == 2
    assert "DATABASE_URL is not set" in capsys.readouterr().err


async def test_seed_glossary_without_any_url_exits_2_and_names_the_variable(workdir, capsys):
    assert await seed_module().run(["--tenant", "x"]) == 2
    assert "DATABASE_URL is not set" in capsys.readouterr().err


async def test_a_bad_url_in_the_dotenv_file_is_named_but_not_printed(workdir, capsys):
    (workdir / ".env").write_text("DATABASE_URL=mysql://user:hunter2@host/db\n", encoding="utf-8")
    assert load_add_service().main(["list"]) == 2
    captured = capsys.readouterr()
    assert "postgresql+asyncpg://" in captured.err
    assert "hunter2" not in captured.err + captured.out
