"""Export limits at the service, on Postgres."""
from __future__ import annotations

import pytest
from sqlalchemy import text

from tests.helpers_glossary import add_tenants
from translation_service.glossary.languages import ENTRY_LANGUAGES
from translation_service.glossary.service import ExportTooLarge, GlossaryService

pytestmark = pytest.mark.pg


def service(session, max_rows: int) -> GlossaryService:
    return GlossaryService(session, "t1", max_term_chars=100, export_max_rows=max_rows)


@pytest.fixture
async def db(pg):
    await add_tenants(pg.sessionmaker, "t1")
    return pg


async def test_two_native_terms_in_one_language_are_two_rows_and_count_against_the_limit(db):
    async with db.sessionmaker() as session:
        svc = service(session, 1)
        await svc.create(english_term="farming", language="kn", native_term="ಒಂದು", status="ready")
        assert len((await svc.export("ready")).rows) == 1
        await svc.create(english_term="farming", language="kn", native_term="ಎರಡು", status="ready")
        with pytest.raises(ExportTooLarge):
            await svc.export("ready")


async def insert(session, entry_id: str, language: str, native: str) -> None:
    await session.execute(text(
        "INSERT INTO glossary_entries (id, tenant_id, english_term, language, native_term, status) "
        "VALUES (:id, 't1', 'farming', :language, :native, 'ready')"), {"id": entry_id, "language": language, "native": native})


async def test_the_entry_past_the_22nd_is_read_too_so_its_extra_row_counts(db):
    """22 entries fill one row; a 23rd (a second native term) makes the second row. It has the highest id: the one a cut at 22 loses."""
    async with db.sessionmaker() as session:
        for index, language in enumerate(ENTRY_LANGUAGES):
            await insert(session, f"00000000-0000-0000-0000-{index:012d}", language, f"ಪದ-{language}")
        await session.commit()
        svc = service(session, 1)
        assert len((await svc.export("ready")).rows) == 1
        await insert(session, "ffffffff-ffff-ffff-ffff-ffffffffffff", "kn", "ಎರಡನೆಯದು")
        await session.commit()
        with pytest.raises(ExportTooLarge):
            await svc.export("ready")


async def test_exactly_the_limit_exports_and_one_more_row_raises(db):
    async with db.sessionmaker() as session:
        svc = service(session, 3)
        for index in range(3):
            await svc.create(english_term=f"term{index}", language="kn", native_term=f"ಪದ{index}", status="ready")
        assert len((await svc.export("ready")).rows) == 3
        await svc.create(english_term="term3", language="kn", native_term="ಪದ3", status="ready")
        with pytest.raises(ExportTooLarge):
            await svc.export("ready")


async def test_a_refused_export_marks_no_entry(db):
    async with db.sessionmaker() as session:
        svc = service(session, 1)
        first = await svc.create(english_term="a", language="kn", native_term="ಎ", status="ready")
        await svc.create(english_term="b", language="kn", native_term="ಬ", status="ready")
        first_id = first.id
        with pytest.raises(ExportTooLarge):
            await svc.export("ready")
        assert (await svc.get(first_id)).export_id is None
