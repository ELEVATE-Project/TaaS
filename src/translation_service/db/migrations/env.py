"""
Alembic environment, async. The database URL is, in this order: `-x url=...` on the command line, `sqlalchemy.url` of the ini file
(only tests set it), DATABASE_URL from the environment or a `.env` file in the working directory. It uses DatabaseSettings instead of
translation_service.config because the full Settings need provider credentials that a migration does not.
"""
from __future__ import annotations

import asyncio
from logging.config import fileConfig

from alembic import context
from sqlalchemy import pool
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import create_async_engine

from translation_service.db.models import Base
from translation_service.dbsettings import DatabaseUrlError, load_database_url

config = context.config
# The service configures its own logging; only the alembic command line wants the ini file's logging.
if config.config_file_name is not None and config.attributes.get("configure_logger", True):
    fileConfig(config.config_file_name, disable_existing_loggers=False)

target_metadata = Base.metadata


def database_url() -> str:
    from_command_line = context.get_x_argument(as_dictionary=True).get("url")
    if from_command_line is not None and len(from_command_line.strip()) > 0:
        return from_command_line.strip()
    from_ini = config.get_main_option("sqlalchemy.url")
    if from_ini is not None and len(from_ini.strip()) > 0:
        return from_ini.strip()
    try:
        return load_database_url()
    except DatabaseUrlError as error:
        raise RuntimeError(str(error)) from None


def run_migrations_offline() -> None:
    """Emit the SQL instead of running it (`alembic upgrade head --sql`)."""
    context.configure(url=database_url(), target_metadata=target_metadata, literal_binds=True, dialect_opts={"paramstyle": "named"})
    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection: Connection) -> None:
    context.configure(connection=connection, target_metadata=target_metadata)
    with context.begin_transaction():
        context.run_migrations()


async def run_migrations_online() -> None:
    engine = create_async_engine(database_url(), poolclass=pool.NullPool)
    try:
        async with engine.connect() as connection:
            await connection.run_sync(do_run_migrations)
    finally:
        await engine.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    asyncio.run(run_migrations_online())
