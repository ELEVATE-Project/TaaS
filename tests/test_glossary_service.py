"""The service on its own: the change hook, races on the unique index, and what a failed write leaves behind."""
from __future__ import annotations

import asyncio
import uuid

import pytest
from sqlalchemy import func, select

from tests.helpers_glossary import FARMING, add_tenants
from translation_service.db.models import GlossaryEntry
from translation_service.glossary.rules import InvalidEntry
from translation_service.glossary.service import (
    DuplicateEntry,
    EntryConflict,
    EntryNotFound,
    ExportNotFound,
    ExportTooLarge,
    GlossaryService,
)

pytestmark = pytest.mark.pg


class Calls:
    def __init__(self) -> None:
        self.tenants: list[str] = []

    def __call__(self, tenant_id: str) -> None:
        self.tenants.append(tenant_id)


def service(session, tenant="t1", calls: Calls | None = None, **kwargs) -> GlossaryService:
    return GlossaryService(session, tenant, max_term_chars=100, export_max_rows=kwargs.pop("export_max_rows", 100),
                           on_change=calls, **kwargs)


FIELDS = dict(english_term="farming", language="kn", native_term=FARMING, also_ok=["agriculture"], wrong_english=["business"])


@pytest.fixture
async def db(pg):
    await add_tenants(pg.sessionmaker, "t1", "t2")
    return pg


async def count(db) -> int:
    async with db.sessionmaker() as session:
        return (await session.execute(select(func.count()).select_from(GlossaryEntry))).scalar_one()


async def test_every_successful_change_tells_the_hook_which_tenant(db):
    calls = Calls()
    async with db.sessionmaker() as session:
        svc = service(session, calls=calls)
        entry = await svc.create(**FIELDS)
        await svc.update(entry.id, {"status": "ready"})
        await svc.update(entry.id, {"status": "draft"})
        await svc.delete(entry.id)
    assert calls.tenants == ["t1"] * 4


async def test_failed_or_empty_changes_do_not_call_the_hook(db):
    calls = Calls()
    async with db.sessionmaker() as session:
        svc = service(session, calls=calls)
        entry = await svc.create(**FIELDS)
        entry_id, note = entry.id, entry.note               # read now: a refused write rolls the session back and expires the entry
        calls.tenants.clear()
        with pytest.raises(DuplicateEntry):
            await svc.create(**FIELDS)
        with pytest.raises(InvalidEntry):
            await svc.update(entry_id, {"english_term": ""})
        with pytest.raises(EntryConflict):
            await svc.update(entry_id, {"status": "accepted"})
        await svc.update(entry_id, {"note": note})
        with pytest.raises(EntryNotFound):
            await svc.delete(uuid.uuid4())
        assert (await svc.export("ready")).rows == []
    assert calls.tenants == []


async def test_export_does_not_call_the_hook_but_a_confirm_that_moved_entries_does(db):
    calls = Calls()
    async with db.sessionmaker() as session:
        svc = service(session, calls=calls)
        await svc.create(**FIELDS, status="ready")
        calls.tenants.clear()
        result = await svc.export("ready")
        assert calls.tenants == []
        assert await svc.confirm(result.export_id) == 1
        assert await svc.confirm(result.export_id) == 0
    assert calls.tenants == ["t1"]


async def test_the_service_works_without_a_hook(db):
    async with db.sessionmaker() as session:
        entry = await service(session).create(**FIELDS)
    assert entry.status == "draft"


async def test_two_creates_at_once_give_one_entry_and_one_duplicate_error(db):
    async def attempt():
        async with db.sessionmaker() as session:
            return await service(session).create(**FIELDS)

    results = await asyncio.gather(*[attempt() for _ in range(4)], return_exceptions=True)
    created = [r for r in results if isinstance(r, GlossaryEntry)]
    duplicates = [r for r in results if isinstance(r, DuplicateEntry)]
    assert len(created) == 1 and len(duplicates) == 3
    assert all(d.existing_id == created[0].id for d in duplicates)
    assert await count(db) == 1


async def test_a_unique_violation_on_update_names_the_other_entry_and_changes_nothing(db):
    async with db.sessionmaker() as session:
        svc = service(session)
        other = await svc.create(**FIELDS)
        entry = await svc.create(**{**FIELDS, "native_term": "ಕೃಷಿ"})
    async with db.sessionmaker() as session:
        with pytest.raises(DuplicateEntry) as caught:
            await service(session).update(entry.id, {"native_term": FARMING})
        assert caught.value.existing_id == other.id
    async with db.sessionmaker() as session:
        assert (await service(session).get(entry.id)).native_term == "ಕೃಷಿ"


async def test_a_refused_create_leaves_the_session_usable(db):
    async with db.sessionmaker() as session:
        svc = service(session)
        await svc.create(**FIELDS)
        with pytest.raises(DuplicateEntry):
            await svc.create(**FIELDS)
        other = await svc.create(**{**FIELDS, "language": "hi"})
        assert other.language == "hi"
    assert await count(db) == 2


async def test_an_entry_of_a_tenant_that_does_not_exist_is_an_error_not_a_duplicate(db):
    from sqlalchemy.exc import IntegrityError
    async with db.sessionmaker() as session:
        with pytest.raises(IntegrityError):
            await service(session, tenant="nobody").create(**FIELDS)


async def test_create_only_accepts_draft_or_ready(db):
    async with db.sessionmaker() as session:
        with pytest.raises(ValueError, match="draft or ready"):
            await service(session).create(**FIELDS, status="sent")


async def test_update_refuses_unknown_empty_and_null_changes(db):
    async with db.sessionmaker() as session:
        svc = service(session)
        entry = await svc.create(**FIELDS)
        for changes in ({}, {"tenant_id": "t2"}, {"id": "x"}, {"export_id": None}, {"native_term": None}):
            with pytest.raises(InvalidEntry):
                await svc.update(entry.id, changes)


async def test_list_validates_its_filters(db):
    async with db.sessionmaker() as session:
        svc = service(session)
        with pytest.raises(InvalidEntry):
            await svc.list(status="bogus")
        with pytest.raises(InvalidEntry):
            await svc.list(language="en")


async def test_export_refuses_an_unknown_status_and_a_too_large_file(db):
    async with db.sessionmaker() as session:
        svc = service(session, export_max_rows=1)
        with pytest.raises(InvalidEntry):
            await svc.export("rejected")
        await svc.create(**FIELDS, status="ready")
        await svc.create(**{**FIELDS, "english_term": "water", "native_term": "ನೀರು"}, status="ready")
        with pytest.raises(ExportTooLarge):
            await svc.export("ready")


async def test_confirm_of_an_unknown_export_is_not_found(db):
    async with db.sessionmaker() as session:
        with pytest.raises(ExportNotFound):
            await service(session).confirm(uuid.uuid4())


async def test_export_all_leaves_out_rejected_entries(db):
    async with db.sessionmaker() as session:
        svc = service(session)
        await svc.create(**FIELDS, status="ready")
        rejected = await svc.create(**{**FIELDS, "english_term": "water", "native_term": "ನೀರು"})
        await svc.update(rejected.id, {"status": "rejected"})
        await svc.create(**{**FIELDS, "english_term": "soil", "native_term": "ಮಣ್ಣು"})
        assert [r[0] for r in (await svc.export("all")).rows] == ["farming", "soil"]
