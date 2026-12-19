"""Real concurrent writers on Postgres: lock order (no deadlocks), export content read under the lock, and very large exports."""
from __future__ import annotations

import asyncio
import datetime as dt
import random
import uuid

import pytest
from sqlalchemy import select, text, update

from tests.helpers_glossary import add_tenants, build_app, client_for, create_entry
from translation_service.db.models import GlossaryEntry
from translation_service.glossary.export import export_id_for
from translation_service.glossary.languages import ENTRY_LANGUAGES
from translation_service.glossary.service import GlossaryService

pytestmark = pytest.mark.pg


def service(session, **kwargs) -> GlossaryService:
    return GlossaryService(session, "t1", max_term_chars=100, export_max_rows=kwargs.pop("export_max_rows", 100))


async def entry_of(pg, entry_id: uuid.UUID) -> GlossaryEntry:
    async with pg.sessionmaker() as session:
        return (await session.execute(select(GlossaryEntry).where(GlossaryEntry.id == entry_id))).scalar_one()


@pytest.fixture
async def db(pg):
    await add_tenants(pg.sessionmaker, "t1", "t2")
    return pg


async def patch_like_a_route(session, entry_id: uuid.UUID, **values) -> None:
    """What PATCH {native_term, status} does to the row, left uncommitted so the test decides when the lock is released."""
    await session.execute(select(GlossaryEntry).where(GlossaryEntry.id == entry_id).with_for_update())
    await session.execute(update(GlossaryEntry).where(GlossaryEntry.id == entry_id).values(
        export_id=None, updated_at=dt.datetime.now(dt.timezone.utc), **values))


async def blocked_export(db, status: str):
    """Start an export while a writer holds the row lock; returns the task and checks it is really waiting."""
    async def run():
        async with db.sessionmaker() as session:
            return await service(session).export(status)

    task = asyncio.create_task(run())
    await asyncio.sleep(0.5)
    assert not task.done(), "the export did not wait for the lock held by the change"
    return task


# ------------------------------------------------------------------ the interleaving of fix 2
async def test_an_export_that_waits_for_a_change_does_not_stamp_an_id_on_the_old_content(db):
    async with db.sessionmaker() as session:
        entry = await service(session).create(english_term="farming", language="kn", native_term="ಹಳೆಯ")
        entry_id = entry.id
    async with db.sessionmaker() as writer:
        await patch_like_a_route(writer, entry_id, native_term="ಹೊಸ", status="ready")
        task = await blocked_export(db, "draft")
        await writer.commit()
    result = await task
    assert result.rows == []                                      # the entry is not a draft any more: it is not in this file
    stored = await entry_of(db, entry_id)
    assert (stored.native_term, stored.status, stored.export_id) == ("ಹೊಸ", "ready", None)
    async with db.sessionmaker() as session:
        with pytest.raises(Exception, match="Export not found"):
            await service(session).confirm(result.export_id)
    assert (await entry_of(db, entry_id)).status == "ready"


async def test_an_export_that_waits_for_a_change_contains_the_new_content_and_its_id_confirms_exactly_that(db):
    async with db.sessionmaker() as session:
        entry = await service(session).create(english_term="farming", language="kn", native_term="ಹಳೆಯ")
        entry_id = entry.id
    async with db.sessionmaker() as writer:
        await patch_like_a_route(writer, entry_id, native_term="ಹೊಸ", status="ready")
        task = await blocked_export(db, "all")
        await writer.commit()
    result = await task
    kn = 1 + ENTRY_LANGUAGES.index("kn")
    assert [row[kn] for row in result.rows] == ["ಹೊಸ"]
    stored = await entry_of(db, entry_id)
    assert stored.export_id == result.export_id == export_id_for("t1", "all", [stored])
    async with db.sessionmaker() as session:
        assert await service(session).confirm(result.export_id) == 1
    confirmed = await entry_of(db, entry_id)
    assert (confirmed.status, confirmed.native_term) == ("sent", "ಹೊಸ")


async def test_a_change_that_waits_for_an_export_clears_the_id_the_export_wrote(db):
    async with db.sessionmaker() as session:
        entry = await service(session).create(english_term="farming", language="kn", native_term="ಹಳೆಯ")
        entry_id = entry.id

    async def change():
        async with db.sessionmaker() as session:
            return await service(session).update(entry_id, {"native_term": "ಹೊಸ", "status": "ready"})

    async with db.sessionmaker() as holder:
        await holder.execute(select(GlossaryEntry).where(GlossaryEntry.id == entry_id).with_for_update())      # an export holds the lock
        task = asyncio.create_task(change())
        await asyncio.sleep(0.5)
        assert not task.done()
        await holder.execute(update(GlossaryEntry).where(GlossaryEntry.id == entry_id).values(export_id=uuid.uuid4()))
        await holder.commit()
    await task
    stored = await entry_of(db, entry_id)
    assert (stored.native_term, stored.status, stored.export_id) == ("ಹೊಸ", "ready", None)


# ------------------------------------------------------------------ stress: no deadlock, no content sent that was never exported
async def test_many_workers_exporting_confirming_and_editing_never_fail_and_only_exported_content_is_sent(db):
    app = build_app(db.sessionmaker)
    names = [f"term{i}" for i in range(40)]
    async with client_for(app, "t1") as setup:
        entries = [await create_entry(setup, status="ready", english_term=name, native_term=f"{name}-v0", also_ok=[], wrong_english=[])
                   for name in names]
    exported: set[tuple[str, str]] = set()                        # (english, native) in some export file
    export_ids: list[str] = []
    codes: list[tuple[str, int]] = []
    counter = iter(range(1, 100_000))
    kn = 1 + ENTRY_LANGUAGES.index("kn")

    async def worker(seed: int) -> None:
        rng = random.Random(seed)
        async with client_for(app, "t1") as client:
            for _ in range(40):
                action = rng.choice(["export", "export", "confirm", "confirm", "edit", "edit"])
                if action == "export":
                    status = rng.choice(["ready", "all", "draft"])
                    response = await client.get("/v1/glossary/export", params={"format": "json", "status": status})
                    codes.append(("export", response.status_code))
                    if response.status_code == 200:
                        exported.update((row[0], row[kn]) for row in response.json()["rows"] if row[kn] != "")
                        export_ids.append(response.headers["x-export-id"])
                elif action == "confirm" and len(export_ids) > 0:
                    response = await client.post("/v1/glossary/export/confirm", json={"export_id": rng.choice(export_ids[-6:])})
                    codes.append(("confirm", response.status_code))
                elif action == "edit":
                    entry = rng.choice(entries)
                    url = f"/v1/glossary/entries/{entry['id']}"
                    for body in ({"status": "draft"}, {"native_term": f"{entry['english_term']}-v{next(counter)}"}, {"status": "ready"}):
                        response = await client.patch(url, json=body)
                        codes.append(("patch", response.status_code))

    await asyncio.gather(*[worker(seed) for seed in range(16)])
    failures = [(kind, code) for kind, code in codes if code not in (200, 404, 409)]
    assert failures == []
    assert len(codes) > 100
    async with db.sessionmaker() as session:
        sent = (await session.execute(select(GlossaryEntry).where(GlossaryEntry.status == "sent"))).scalars().all()
    assert len(sent) > 0, "the stress run never confirmed anything: it proves nothing"
    never_exported = [(e.english_term, e.native_term) for e in sent if (e.english_term, e.native_term) not in exported]
    assert never_exported == []


# ------------------------------------------------------------------ size
async def test_export_and_confirm_work_for_more_entries_than_a_statement_can_have_parameters(db):
    async with db.sessionmaker() as session:
        await session.execute(text(
            "INSERT INTO glossary_entries (tenant_id, english_term, language, native_term, status) "
            "SELECT 't1', 'word' || g, 'kn', 'n' || g, 'ready' FROM generate_series(1, 35000) AS g"))
        await session.commit()
    async with db.sessionmaker() as session:
        result = await service(session, export_max_rows=40_000).export("ready")
    assert len(result.rows) == 35_000
    async with db.sessionmaker() as session:
        assert await service(session, export_max_rows=40_000).confirm(result.export_id) == 35_000
    async with db.sessionmaker() as session:
        statuses = (await session.execute(text("SELECT status, count(*) FROM glossary_entries GROUP BY status"))).all()
    assert [(s, n) for s, n in statuses] == [("sent", 35_000)]
