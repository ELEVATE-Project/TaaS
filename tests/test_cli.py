from __future__ import annotations

import asyncio
import datetime as dt
import json
import subprocess
import sys

import pytest
from sqlalchemy import select, update

from tests.helpers_ops import finished_summary
from translation_service import cli
from translation_service.config import Settings
from translation_service.db.models import RequestLog
from translation_service.request_log import record_request


@pytest.fixture
def clean_environment(monkeypatch, tmp_path):
    """No .env file and none of the service's variables from the machine."""
    monkeypatch.chdir(tmp_path)
    for name in Settings.model_fields:
        monkeypatch.delenv(name, raising=False)


async def run_cli(*argv: str) -> int:
    """The command runs its own event loop, so it gets a thread of its own."""
    return await asyncio.to_thread(cli.main, list(argv))


async def seed_rows(db, ages_in_days: dict[str, float]) -> None:
    for request_id, age in ages_in_days.items():
        await record_request(db.sessionmaker, finished_summary(), request_id=request_id, http_status=200, latency_ms=1)
        async with db.sessionmaker() as session:
            created = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=age)
            await session.execute(update(RequestLog).where(RequestLog.request_id == request_id).values(created_at=created))
            await session.commit()


async def remaining(db) -> list[str]:
    async with db.sessionmaker() as session:
        return sorted((await session.execute(select(RequestLog.request_id))).scalars())


# ---------------------------------------------------------------- purge-request-log
async def test_purge_with_days_deletes_older_rows_and_prints_the_count(pg, clean_environment, monkeypatch, capsys):
    monkeypatch.setenv("DATABASE_URL", pg.url)
    monkeypatch.setenv("BHASHINI_TOKEN", "synthetic")
    await seed_rows(pg, {"req_old1": 40, "req_old2": 31, "req_new": 2})
    assert await run_cli("purge-request-log", "--days", "30") == 0
    assert capsys.readouterr().out.strip() == "deleted 2 request_log rows older than 30 days"
    assert await remaining(pg) == ["req_new"]


async def test_purge_defaults_to_the_retention_days_of_the_environment(pg, clean_environment, monkeypatch, capsys):
    monkeypatch.setenv("DATABASE_URL", pg.url)
    monkeypatch.setenv("BHASHINI_TOKEN", "synthetic")
    monkeypatch.setenv("REQUEST_LOG_RETENTION_DAYS", "7")
    await seed_rows(pg, {"req_8d": 8, "req_6d": 6})
    assert await run_cli("purge-request-log") == 0
    assert "deleted 1 request_log rows older than 7 days" in capsys.readouterr().out
    assert await remaining(pg) == ["req_6d"]


async def test_purge_needs_no_provider_credentials_at_all(pg, clean_environment, monkeypatch, capsys):
    monkeypatch.setenv("DATABASE_URL", pg.url)               # no BHASHINI_TOKEN, no ALLOWED_PROVIDERS, nothing else
    await seed_rows(pg, {"req_old": 100})
    assert await run_cli("purge-request-log") == 0
    assert capsys.readouterr().out.startswith("deleted 1 request_log rows older than 90 days")


async def test_purge_with_nothing_to_delete_prints_zero(pg, clean_environment, monkeypatch, capsys):
    monkeypatch.setenv("DATABASE_URL", pg.url)
    assert await run_cli("purge-request-log") == 0
    assert capsys.readouterr().out.startswith("deleted 0 request_log rows")


def test_purge_with_a_bad_environment_names_the_variable_and_never_prints_its_value(clean_environment, monkeypatch, capsys):
    monkeypatch.setenv("DATABASE_URL", "mysql://user:hunter2@host/db")
    monkeypatch.setenv("BHASHINI_TOKEN", "synthetic")
    assert cli.main(["purge-request-log"]) == 2
    err = capsys.readouterr().err
    assert "DATABASE_URL" in err
    assert "hunter2" not in err


@pytest.mark.parametrize("days", ["0", "-5", "many"])
def test_purge_refuses_a_bad_retention_from_the_environment(days, clean_environment, monkeypatch, capsys):
    monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://u:hunter2@localhost/db")
    monkeypatch.setenv("REQUEST_LOG_RETENTION_DAYS", days)
    assert cli.main(["purge-request-log"]) == 2
    err = capsys.readouterr().err
    assert "REQUEST_LOG_RETENTION_DAYS" in err
    assert "hunter2" not in err


def test_purge_without_a_database_url_reports_the_missing_variable(clean_environment, capsys):
    assert cli.main(["purge-request-log"]) == 2
    assert "DATABASE_URL" in capsys.readouterr().err


@pytest.mark.parametrize("days", ["0", "-3", "many", "1.5"])
def test_purge_refuses_a_bad_days_value(days, capsys):
    with pytest.raises(SystemExit) as stop:
        cli.main(["purge-request-log", "--days", days])
    assert stop.value.code == 2
    assert "days" in capsys.readouterr().err


def test_a_command_is_required(capsys):
    with pytest.raises(SystemExit) as stop:
        cli.main([])
    assert stop.value.code == 2


# ---------------------------------------------------------------- export-openapi
def test_export_writes_valid_json_with_sorted_keys_and_a_trailing_newline(tmp_path, clean_environment, capsys):
    target = tmp_path / "out" / "openapi.json"
    assert cli.main(["export-openapi", str(target)]) == 0
    text = target.read_text(encoding="utf-8")
    assert text.endswith("}\n") and not text.endswith("\n\n")
    document = json.loads(text)
    assert document["info"]["title"] == "TaaS: Translation as a Service"
    assert "/health" in document["paths"] and "/ready" in document["paths"]
    assert "/v1/requests/{request_id}" in document["paths"]
    assert text == json.dumps(document, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    assert f"wrote {target}" in capsys.readouterr().out


def test_export_is_deterministic(tmp_path, clean_environment):
    first, second = tmp_path / "a.json", tmp_path / "b.json"
    cli.main(["export-openapi", str(first)])
    cli.main(["export-openapi", str(second)])
    assert first.read_bytes() == second.read_bytes()


def test_export_needs_no_environment_at_all(tmp_path, clean_environment):
    assert cli.main(["export-openapi", str(tmp_path / "o.json")]) == 0


def test_check_passes_on_a_current_file_and_writes_nothing(tmp_path, clean_environment, capsys):
    target = tmp_path / "openapi.json"
    cli.main(["export-openapi", str(target)])
    before = target.stat().st_mtime_ns
    assert cli.main(["export-openapi", str(target), "--check"]) == 0
    assert target.stat().st_mtime_ns == before
    assert "up to date" in capsys.readouterr().out


def test_check_fails_when_the_file_differs_and_leaves_it_alone(tmp_path, clean_environment, capsys):
    target = tmp_path / "openapi.json"
    cli.main(["export-openapi", str(target)])
    stale = target.read_text(encoding="utf-8").replace('"TaaS: Translation as a Service"', '"something-else"')
    assert stale != target.read_text(encoding="utf-8")        # the replacement really changed the file
    target.write_text(stale, encoding="utf-8")
    assert cli.main(["export-openapi", str(target), "--check"]) == 1
    assert target.read_text(encoding="utf-8") == stale
    assert "out of date" in capsys.readouterr().err


def test_check_fails_when_the_file_is_missing_and_does_not_create_it(tmp_path, clean_environment):
    target = tmp_path / "missing.json"
    assert cli.main(["export-openapi", str(target), "--check"]) == 1
    assert not target.exists()


def test_check_fails_on_a_trailing_whitespace_difference(tmp_path, clean_environment):
    target = tmp_path / "openapi.json"
    cli.main(["export-openapi", str(target)])
    target.write_text(target.read_text(encoding="utf-8") + "\n", encoding="utf-8")
    assert cli.main(["export-openapi", str(target), "--check"]) == 1


def test_the_module_runs_as_a_program(tmp_path):
    target = tmp_path / "openapi.json"
    result = subprocess.run([sys.executable, "-m", "translation_service.cli", "export-openapi", str(target)],
                            cwd=tmp_path, capture_output=True, text=True, timeout=120, check=False)
    assert result.returncode == 0, result.stderr
    assert "/health" in json.loads(target.read_text(encoding="utf-8"))["paths"]
