"""scripts/seed_glossary.py: the first entry, run twice, and a tenant that does not exist."""
from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest
from sqlalchemy import select

from tests.helpers_glossary import FARMING, add_tenants
from translation_service.db.models import GlossaryEntry

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "seed_glossary.py"


def load_script():
    spec = importlib.util.spec_from_file_location("seed_glossary", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


async def entries(pg) -> list[GlossaryEntry]:
    async with pg.sessionmaker() as session:
        return list((await session.execute(select(GlossaryEntry))).scalars().all())


@pytest.mark.pg
async def test_the_first_entry_is_added_as_the_plan_says(pg):
    await add_tenants(pg.sessionmaker, "mitra")
    message = await load_script().seed(pg.sessionmaker, "mitra")
    (entry,) = await entries(pg)
    assert message.startswith("added entry")
    assert (entry.tenant_id, entry.english_term, entry.language, entry.native_term) == ("mitra", "farming", "kn", FARMING)
    assert (entry.also_ok, entry.wrong_english, entry.note, entry.status) == (
        ["agriculture", "cultivation"], ["business"], "Bhashini Indic-trans-v4 returns business", "ready")


@pytest.mark.pg
async def test_running_it_twice_is_a_no_op_that_says_so(pg):
    await add_tenants(pg.sessionmaker, "mitra")
    script = load_script()
    await script.seed(pg.sessionmaker, "mitra")
    (first,) = await entries(pg)
    message = await script.seed(pg.sessionmaker, "mitra")
    assert message.startswith("nothing to do")
    assert str(first.id) in message
    (again,) = await entries(pg)
    assert again.updated_at == first.updated_at and again.id == first.id


@pytest.mark.pg
async def test_an_unknown_tenant_is_a_clear_error_and_nothing_is_written(pg):
    script = load_script()
    with pytest.raises(script.SeedError, match="tenant 'ghost' does not exist"):
        await script.seed(pg.sessionmaker, "ghost")
    assert await entries(pg) == []


@pytest.mark.pg
async def test_each_tenant_gets_its_own_entry(pg):
    await add_tenants(pg.sessionmaker, "a", "b")
    script = load_script()
    await script.seed(pg.sessionmaker, "a")
    assert (await script.seed(pg.sessionmaker, "b")).startswith("added entry")
    assert len(await entries(pg)) == 2


@pytest.mark.pg
async def test_the_command_line_reports_a_missing_database_url_and_an_unknown_tenant(pg, monkeypatch, capsys):
    script = load_script()
    monkeypatch.delenv("DATABASE_URL", raising=False)
    assert await script.run(["--tenant", "mitra"]) == 2
    assert "DATABASE_URL is not set" in capsys.readouterr().err
    monkeypatch.setenv("DATABASE_URL", pg.url)
    assert await script.run(["--tenant", "ghost"]) == 1
    assert "tenant 'ghost' does not exist" in capsys.readouterr().err


@pytest.mark.pg
async def test_the_command_line_adds_the_entry_then_reports_nothing_to_do(pg, monkeypatch, capsys):
    await add_tenants(pg.sessionmaker, "mitra")
    script = load_script()
    monkeypatch.setenv("DATABASE_URL", pg.url)
    assert await script.run(["--tenant", "mitra"]) == 0
    assert "added entry" in capsys.readouterr().out
    assert await script.run(["--tenant", "mitra"]) == 0
    assert "nothing to do" in capsys.readouterr().out
    assert len(await entries(pg)) == 1


def test_the_seed_entry_is_valid_for_the_service_rules():
    from translation_service.glossary.rules import clean_native_term, clean_word_list
    entry = load_script().ENTRY
    assert clean_native_term(entry["native_term"], 100) == entry["native_term"]
    assert clean_word_list(entry["also_ok"], "also_ok", 100, entry["english_term"]) == entry["also_ok"]
