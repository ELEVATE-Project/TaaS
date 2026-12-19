"""
Command line of the service (`translation-service ...`).

  purge-request-log [--days N]        delete request_log rows older than N days (default REQUEST_LOG_RETENTION_DAYS); run it from cron
  export-openapi PATH [--check]       write the API description as stable JSON; with --check, exit 1 when the file on disk differs

`purge-request-log` reads only DATABASE_URL and REQUEST_LOG_RETENTION_DAYS (a cron job needs no provider token). `export-openapi`
builds the app from fixed throw-away settings, so it runs in CI without a database, a token or a .env file and always yields the same
document.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections.abc import Sequence
from pathlib import Path

from pydantic import ValidationError, field_validator
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from translation_service.config import Settings
from translation_service.dbsettings import DatabaseSettings
from translation_service.main import create_app
from translation_service.providers.registry import ProviderRegistry
from translation_service.request_log import purge_older_than

EXIT_OK = 0
EXIT_DIFFERENT = 1
EXIT_USAGE = 2


class PurgeSettings(DatabaseSettings):
    """The two settings the purge needs (DATABASE_URL from DatabaseSettings), from the environment or a local .env, and nothing else."""

    REQUEST_LOG_RETENTION_DAYS: int = 90

    @field_validator("REQUEST_LOG_RETENTION_DAYS")
    @classmethod
    def _at_least_one_day(cls, value: int) -> int:
        if value < 1:
            raise ValueError(f"REQUEST_LOG_RETENTION_DAYS must be at least 1, got {value}")
        return value


def _positive_days(text: str) -> int:
    try:
        days = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{text!r} is not a whole number of days") from None
    if days < 1:
        raise argparse.ArgumentTypeError("days must be at least 1")
    return days


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="translation-service", description="Operations commands of the translation service.")
    commands = parser.add_subparsers(dest="command", required=True)

    purge = commands.add_parser("purge-request-log", help="delete request_log rows older than the retention period")
    purge.add_argument("--days", type=_positive_days, default=None,
                       help="keep this many days (default: REQUEST_LOG_RETENTION_DAYS from the environment)")

    export = commands.add_parser("export-openapi", help="write the OpenAPI document as stable JSON")
    export.add_argument("path", type=Path, help="file to write, for example docs/openapi.json")
    export.add_argument("--check", action="store_true", help="write nothing; exit 1 when the file is missing or differs")
    return parser


def _purge_settings_from_environment() -> PurgeSettings | None:
    """The purge settings, or None after printing which variables are wrong (names and messages only: a value may be a secret)."""
    try:
        return PurgeSettings()  # type: ignore[call-arg]
    except ValidationError as exc:
        print("error: invalid configuration", file=sys.stderr)
        for problem in exc.errors():
            name = ".".join(str(part) for part in problem["loc"])
            print(f"  {name}: {problem['msg']}", file=sys.stderr)
        return None


async def _purge(database_url: str, days: int) -> int:
    engine = create_async_engine(database_url, pool_size=1, max_overflow=0)
    try:
        return await purge_older_than(async_sessionmaker(engine, expire_on_commit=False), days)
    finally:
        await engine.dispose()


def purge_request_log(days: int | None) -> int:
    settings = _purge_settings_from_environment()
    if settings is None:
        return EXIT_USAGE
    keep_days = settings.REQUEST_LOG_RETENTION_DAYS if days is None else days
    deleted = asyncio.run(_purge(settings.DATABASE_URL, keep_days))
    print(f"deleted {deleted} request_log rows older than {keep_days} days")
    return EXIT_OK


def openapi_document() -> str:
    """The OpenAPI JSON of the app built from throw-away settings: sorted keys, 2 space indent, trailing newline."""
    settings = Settings(_env_file=None, DATABASE_URL="postgresql+asyncpg://x:x@localhost/x", BHASHINI_TOKEN="x",
                        ALLOWED_PROVIDERS="bhashini")  # type: ignore[call-arg]
    app = create_app(settings, registry=ProviderRegistry({}))
    return json.dumps(app.openapi(), indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def export_openapi(path: Path, check: bool) -> int:
    document = openapi_document()
    if check:
        current = path.read_text(encoding="utf-8") if path.is_file() else None
        if current == document:
            print(f"{path} is up to date")
            return EXIT_OK
        print(f"{path} is missing or out of date: run `translation-service export-openapi {path}`", file=sys.stderr)
        return EXIT_DIFFERENT
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(document, encoding="utf-8")
    print(f"wrote {path}")
    return EXIT_OK


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "purge-request-log":
        return purge_request_log(args.days)
    return export_openapi(args.path, args.check)


if __name__ == "__main__":
    raise SystemExit(main())
