"""
The database URL for the programs that need only the database: the Alembic migrations, scripts/add_service.py, scripts/seed_glossary.py
and `translation-service purge-request-log`. They must not need provider credentials, so they do not load the full Settings.

DATABASE_URL is read the way the service reads it: from the environment, else from a `.env` file in the working directory (so
`cp .env.example .env` works for all of them). A wrong URL is reported by name only: the value holds the password and is never printed.
"""
from __future__ import annotations

from pydantic import ValidationError, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

ASYNCPG_PREFIX = "postgresql+asyncpg://"
NOT_SET = "DATABASE_URL is not set (an asyncpg URL such as postgresql+asyncpg://user:pass@host:5432/db)"


class DatabaseUrlError(Exception):
    """DATABASE_URL is missing or wrong. The message is safe to print: it never contains the value."""


class DatabaseSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore", case_sensitive=True,
                                      hide_input_in_errors=True)

    DATABASE_URL: str

    @field_validator("DATABASE_URL")
    @classmethod
    def _asyncpg_url(cls, value: str) -> str:
        value = value.strip()
        if len(value) == 0:
            raise ValueError(NOT_SET)
        if not value.startswith(ASYNCPG_PREFIX):
            raise ValueError(f"DATABASE_URL must start with {ASYNCPG_PREFIX} (the service uses the asyncpg driver)")
        return value


def load_database_url() -> str:
    """The validated URL, or DatabaseUrlError with a message that names the problem and never the URL."""
    try:
        return DatabaseSettings().DATABASE_URL  # type: ignore[call-arg]
    except ValidationError as exc:
        problem = exc.errors()[0]
        if problem["type"] == "value_error":
            raise DatabaseUrlError(str(problem["ctx"]["error"])) from None
        raise DatabaseUrlError(NOT_SET) from None
