"""
Real Postgres for tests, opt-in: set TAAS_TEST_DATABASE_URL to an asyncpg URL of a database you may create databases in, for example
postgresql+asyncpg://postgres@localhost:5432/postgres. Every use creates its OWN scratch database (taas_t_<random>), builds the tables
from the ORM models, and drops it afterwards, so tests running at the same time never share data or locks.

    async with scratch_database() as db:
        async with db.sessionmaker() as session: ...

`db.url` is the asyncpg URL of the scratch database (for tests of migrations and of the app with a real engine).
"""
from __future__ import annotations

import asyncio
import contextlib
import os
import threading
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass

from sqlalchemy import text
from sqlalchemy.engine import URL, make_url
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from translation_service.db.models import Base


@dataclass
class ScratchDb:
    url: str
    engine: AsyncEngine
    sessionmaker: async_sessionmaker[AsyncSession]


def admin_url() -> str | None:
    return os.environ.get("TAAS_TEST_DATABASE_URL")


@contextlib.asynccontextmanager
async def scratch_database(create_tables: bool = True) -> AsyncIterator[ScratchDb]:
    admin = admin_url()
    if admin is None:
        raise RuntimeError("TAAS_TEST_DATABASE_URL is not set")
    name = "taas_t_" + uuid.uuid4().hex[:10]
    base: URL = make_url(admin)
    admin_engine = create_async_engine(base, isolation_level="AUTOCOMMIT")
    async with admin_engine.connect() as conn:
        await conn.execute(text(f'CREATE DATABASE "{name}" TEMPLATE template0'))
    url = base.set(database=name)
    engine = create_async_engine(url)
    try:
        if create_tables:
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
        yield ScratchDb(url=url.render_as_string(hide_password=False), engine=engine,
                        sessionmaker=async_sessionmaker(engine, expire_on_commit=False))
    finally:
        await engine.dispose()
        async with admin_engine.connect() as conn:
            await conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        await admin_engine.dispose()


# ---------------------------------------------------------------------------------------------------------------------------------
# One database for the whole test run, emptied before each test. Creating a database per test costs about a second each and made the
# suite take minutes; TRUNCATE of five small tables takes milliseconds and still gives every test an empty database.
# ---------------------------------------------------------------------------------------------------------------------------------
_shared: dict[str, str] = {}
_shared_lock = threading.Lock()


def _in_new_loop(coro_factory):
    """Run an async function to completion on its own event loop in a worker thread (the caller may already be inside a loop)."""
    box: dict = {}

    def target() -> None:
        try:
            box["value"] = asyncio.run(coro_factory())
        except BaseException as exc:  # noqa: BLE001 - re-raised in the caller's thread
            box["error"] = exc

    thread = threading.Thread(target=target)
    thread.start()
    thread.join()
    if "error" in box:
        raise box["error"]
    return box.get("value")


async def _create_shared(admin: str) -> str:
    name = "taas_t_" + uuid.uuid4().hex[:10]
    base = make_url(admin)
    admin_engine = create_async_engine(base, isolation_level="AUTOCOMMIT", poolclass=NullPool, connect_args={"timeout": 20})
    try:
        async with admin_engine.connect() as conn:
            await conn.execute(text(f'CREATE DATABASE "{name}" TEMPLATE template0'))
    finally:
        await admin_engine.dispose()
    engine = create_async_engine(base.set(database=name), poolclass=NullPool)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
    finally:
        await engine.dispose()
    return base.set(database=name).render_as_string(hide_password=False)


async def _drop_shared(admin: str, name: str) -> None:
    admin_engine = create_async_engine(make_url(admin), isolation_level="AUTOCOMMIT", poolclass=NullPool)
    try:
        async with admin_engine.connect() as conn:
            await conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
    finally:
        await admin_engine.dispose()


def shared_database_url() -> str:
    admin = admin_url()
    if admin is None:
        raise RuntimeError("TAAS_TEST_DATABASE_URL is not set")
    with _shared_lock:
        if "error" in _shared:      # creating it failed once: say so at once for every test instead of waiting again in each one
            raise RuntimeError(_shared["error"])
        if "url" not in _shared:
            try:
                _shared["url"] = _in_new_loop(lambda: _create_shared(admin))
            except BaseException as exc:
                _shared["error"] = (f"the shared test database could not be created ({type(exc).__name__}); "
                                    "is another test run creating one?")
                raise RuntimeError(_shared["error"]) from exc
        return _shared["url"]


def drop_shared_database() -> None:
    """Called by the pytest session-finish hook (conftest.py): drops the run's database if one was created."""
    admin = admin_url()
    with _shared_lock:
        url = _shared.pop("url", None)
    if admin is not None and url is not None:
        name = make_url(url).database
        _in_new_loop(lambda: _drop_shared(admin, name))


@contextlib.asynccontextmanager
async def clean_database() -> AsyncIterator[ScratchDb]:
    """The run's shared database with every table emptied. The engine is per test (bound to the test's loop), disposed afterwards."""
    url = shared_database_url()
    engine = create_async_engine(url)     # a normal pool: some tests assert on pool.checkedout()
    tables = ", ".join(f'"{table.name}"' for table in Base.metadata.sorted_tables)
    try:
        async with engine.begin() as conn:
            await conn.execute(text(f"TRUNCATE {tables} RESTART IDENTITY CASCADE"))
        yield ScratchDb(url=url, engine=engine, sessionmaker=async_sessionmaker(engine, expire_on_commit=False))
    finally:
        await engine.dispose()
