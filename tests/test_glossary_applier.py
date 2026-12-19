"""The database backed applier: which entries it uses, its cache, its version, and the off mode that never reads."""
from __future__ import annotations

import datetime as dt

import pytest
from sqlalchemy import update

from tests.conftest import make_settings
from tests.helpers_glossary import FARMING, add_tenants, build_app, client_for, create_entry
from translation_service.db.models import GlossaryEntry
from translation_service.glossary import DbGlossaryApplier, NoopGlossaryApplier, build_applier
from translation_service.glossary.apply import GlossaryInput
from translation_service.glossary.service import GlossaryService

pytestmark = pytest.mark.pg

def parse_utc(text: str) -> dt.datetime:
    """ISO 8601 with a trailing Z; Python 3.10's fromisoformat does not accept the Z."""
    return dt.datetime.fromisoformat(text.replace("Z", "+00:00"))


def version_time(version: str) -> dt.datetime:
    """The time part of a version: '<ISO 8601 UTC>-<8 hex>'."""
    stamp, digest = version.rsplit("-", 1)
    assert len(digest) == 8 and int(digest, 16) >= 0
    return parse_utc(stamp)


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class CountingSessionmaker:
    """Counts how often the applier opens a session, and can run a hook the first time (to simulate a change during a load)."""

    def __init__(self, inner, hook=None):
        self.inner = inner
        self.calls = 0
        self.hook = hook

    def __call__(self):
        self.calls += 1
        if self.hook is not None and self.calls == 1:
            self.hook()
        return self.inner()


class ForbiddenSessionmaker:
    def __call__(self):
        raise AssertionError("the database must not be touched")


def item(source: str, output: str, item_id: str = "a") -> GlossaryInput:
    return GlossaryInput(id=item_id, source_text=source, output_text=output)


async def add_entry(pg, tenant: str = "t1", status: str = "ready", **fields) -> GlossaryEntry:
    values = dict(english_term="farming", language="kn", native_term=FARMING,
                  also_ok=["agriculture", "cultivation"], wrong_english=["business"])
    values.update(fields)
    async with pg.sessionmaker() as session:
        entry = await GlossaryService(session, tenant, max_term_chars=100, export_max_rows=10).create(**values)
        if status != "draft":
            await session.execute(update(GlossaryEntry).where(GlossaryEntry.id == entry.id).values(status=status))
            await session.commit()
        return entry


@pytest.fixture
async def db(pg):
    await add_tenants(pg.sessionmaker, "t1", "t2")
    return pg


def applier_of(pg, clock=None, **settings) -> DbGlossaryApplier:
    return DbGlossaryApplier(pg.sessionmaker, make_settings(**settings), clock=clock if clock is not None else FakeClock())


async def apply(applier, items, mode="replace", tenant="t1", language="kn"):
    return await applier.apply(tenant_id=tenant, mode=mode, source_language=language, items=items)


# ------------------------------------------------------------------ the real cases through the database
async def test_business_becomes_farming(db):
    await add_entry(db)
    outcome = await apply(applier_of(db), [item(f"ನನಗೆ {FARMING} ಇಷ್ಟ", "I want to do business and live a good life.")])
    result = outcome.results["a"]
    assert result.text == "I want to do farming and live a good life."
    assert (result.status, result.corrected) == ("ok", True)
    assert [(a.action, a.term, a.from_text, a.to_text) for a in result.actions] == [("replaced", "farming", "business", "farming")]


async def test_a_capital_is_kept_and_the_action_names_the_entry(db):
    entry = await add_entry(db)
    result = (await apply(applier_of(db), [item(FARMING, "Business")])).results["a"]
    assert result.text == "Farming"
    assert result.actions[0].entry_id == str(entry.id)


async def test_agriculture_and_business_is_not_touched(db):
    await add_entry(db)
    result = (await apply(applier_of(db), [item(FARMING, "Agriculture and business")])).results["a"]
    assert (result.text, result.status, result.corrected, result.actions) == ("Agriculture and business", "ok", False, [])


async def test_a_suffixed_source_matches_and_a_source_without_the_term_does_not(db):
    await add_entry(db)
    outcome = await apply(applier_of(db), [item(FARMING + "ವನ್ನು", "business", "with"), item("ಮನೆ", "business", "without")])
    assert outcome.results["with"].text == "farming"
    without = outcome.results["without"]
    assert (without.text, without.status, without.actions) == ("business", "ok", [])


async def test_neither_right_nor_wrong_needs_review_and_flag_mode_leaves_the_text(db):
    await add_entry(db)
    applier = applier_of(db)
    unknown = (await apply(applier, [item(FARMING, "work on the land")])).results["a"]
    assert (unknown.text, unknown.status, unknown.actions[0].action) == ("work on the land", "needs_review", "flagged")
    flagged = (await apply(applier, [item(FARMING, "business")], mode="flag")).results["a"]
    assert (flagged.text, flagged.status, flagged.corrected) == ("business", "needs_review", False)
    assert flagged.actions[0].from_text == "business"


async def test_several_items_are_answered_by_id(db):
    await add_entry(db)
    outcome = await apply(applier_of(db), [item(FARMING, "business", "1"), item(FARMING, "Agriculture", "2"), item("x", "business", "3")])
    assert {k: v.text for k, v in outcome.results.items()} == {"1": "farming", "2": "Agriculture", "3": "business"}


# ------------------------------------------------------------------ which entries are used
@pytest.mark.parametrize("status, used", [("draft", False), ("rejected", False), ("ready", True), ("sent", True), ("accepted", True)])
async def test_only_ready_sent_and_accepted_entries_act(db, status, used):
    await add_entry(db, status=status)
    result = (await apply(applier_of(db), [item(FARMING, "business")])).results["a"]
    assert (result.text == "farming") is used
    assert (len(result.actions) == 1) is used


async def test_only_entries_of_the_source_language_act(db):
    await add_entry(db, language="hi", native_term="खेती")
    outcome = await apply(applier_of(db), [item("खेती", "business")], language="kn")
    assert outcome.results["a"].text == "business"
    assert outcome.version is None
    assert (await apply(applier_of(db), [item("खेती", "business")], language="hi")).results["a"].text == "farming"


async def test_only_entries_of_the_tenant_act(db):
    await add_entry(db, tenant="t2")
    outcome = await apply(applier_of(db), [item(FARMING, "business")], tenant="t1")
    assert outcome.results["a"].text == "business" and outcome.version is None
    assert (await apply(applier_of(db), [item(FARMING, "business")], tenant="t2")).results["a"].text == "farming"


async def test_the_longest_native_term_goes_first_with_two_database_entries(db):
    await add_entry(db)
    await add_entry(db, english_term="organic farming", native_term="ಸಾವಯವ " + FARMING, also_ok=[], wrong_english=["organic business"])
    result = (await apply(applier_of(db), [item("ಸಾವಯವ " + FARMING, "organic business")])).results["a"]
    assert result.text == "organic farming"
    assert [a.term for a in result.actions] == ["organic farming"]


async def test_a_stored_term_in_another_unicode_form_than_the_source_still_matches(db):
    await add_entry(db, native_term="ಕ್ಷ")
    result = (await apply(applier_of(db), [item("ಕ‍್ಷ", "business")])).results["a"]
    assert result.text == "farming"


# ------------------------------------------------------------------ off mode
async def test_off_reads_nothing_and_returns_every_output_unchanged():
    applier = DbGlossaryApplier(ForbiddenSessionmaker(), make_settings())
    outcome = await apply(applier, [item(FARMING, "business", "1"), item(FARMING, "Agriculture", "2")], mode="off")
    assert {k: (v.text, v.status, v.corrected, v.actions) for k, v in outcome.results.items()} == {
        "1": ("business", "ok", False, []), "2": ("Agriculture", "ok", False, [])}
    assert outcome.version is None


async def test_no_items_means_no_database_read():
    outcome = await apply(DbGlossaryApplier(ForbiddenSessionmaker(), make_settings()), [], mode="replace")
    assert outcome.results == {}


async def test_an_unknown_mode_is_an_error_not_a_silent_pass():
    with pytest.raises(ValueError, match="unknown glossary mode"):
        await apply(DbGlossaryApplier(ForbiddenSessionmaker(), make_settings()), [item("a", "b")], mode="fix")


def test_build_applier_gives_the_database_one_only_when_there_is_a_database():
    assert isinstance(build_applier(make_settings(), ForbiddenSessionmaker()), DbGlossaryApplier)
    assert isinstance(build_applier(make_settings(), None), NoopGlossaryApplier)


# ------------------------------------------------------------------ version
async def test_the_version_is_the_latest_update_among_the_entries_in_use(db):
    older = await add_entry(db)
    newer = await add_entry(db, english_term="water", native_term="ನೀರು", also_ok=[], wrong_english=[])
    await add_entry(db, english_term="ignored", native_term="ಇ", status="draft", also_ok=[], wrong_english=[])
    await add_entry(db, english_term="other lang", language="hi", native_term="ह", also_ok=[], wrong_english=[])
    later = dt.datetime(2030, 1, 2, 3, 4, 5, 678901, tzinfo=dt.timezone.utc)
    async with db.sessionmaker() as session:
        await session.execute(update(GlossaryEntry).where(GlossaryEntry.id == newer.id).values(updated_at=later))
        await session.execute(update(GlossaryEntry).where(GlossaryEntry.status == "draft").values(updated_at=later + dt.timedelta(days=9)))
        await session.execute(update(GlossaryEntry).where(GlossaryEntry.language == "hi").values(updated_at=later + dt.timedelta(days=5)))
        await session.commit()
    outcome = await apply(applier_of(db), [item(FARMING, "business")])
    stamp, digest = outcome.version.rsplit("-", 1)
    assert stamp == "2030-01-02T03:04:05.678901+00:00"
    assert len(digest) == 8 and int(digest, 16) >= 0
    assert older.id != newer.id


async def test_the_version_is_the_same_for_the_same_set_and_differs_for_another_set_with_the_same_latest_update(db):
    first = await add_entry(db)
    second = await add_entry(db, english_term="water", native_term="ನೀರು", also_ok=[], wrong_english=[])
    later = dt.datetime(2030, 1, 2, tzinfo=dt.timezone.utc)
    async with db.sessionmaker() as session:
        await session.execute(update(GlossaryEntry).where(GlossaryEntry.id == second.id).values(updated_at=later))
        await session.commit()
    both = (await apply(applier_of(db, GLOSSARY_CACHE_SECONDS=0), [item(FARMING, "x")])).version
    assert both == (await apply(applier_of(db, GLOSSARY_CACHE_SECONDS=0), [item(FARMING, "x")])).version
    async with db.sessionmaker() as session:                                  # the older entry leaves the set: the latest update stays
        await session.execute(update(GlossaryEntry).where(GlossaryEntry.id == first.id).values(status="rejected"))
        await session.commit()
    alone = (await apply(applier_of(db, GLOSSARY_CACHE_SECONDS=0), [item(FARMING, "x")])).version
    assert alone.rsplit("-", 1)[0] == both.rsplit("-", 1)[0] == "2030-01-02T00:00:00+00:00"
    assert alone != both


async def test_the_version_is_none_without_entries(db):
    assert (await apply(applier_of(db), [item(FARMING, "business")])).version is None


async def test_the_version_follows_a_change(db):
    entry = await add_entry(db)
    applier = applier_of(db, GLOSSARY_CACHE_SECONDS=0)
    before = (await apply(applier, [item(FARMING, "x")])).version
    async with db.sessionmaker() as session:
        await GlossaryService(session, "t1", max_term_chars=100, export_max_rows=10).update(entry.id, {"note": "changed"})
    after = (await apply(applier, [item(FARMING, "x")])).version
    assert version_time(after) > version_time(before)


# ------------------------------------------------------------------ cache
async def test_entries_are_cached_for_the_ttl_and_loaded_again_after_it(db):
    await add_entry(db)
    clock, counter = FakeClock(), CountingSessionmaker(db.sessionmaker)
    applier = DbGlossaryApplier(counter, make_settings(GLOSSARY_CACHE_SECONDS=60), clock=clock)
    await apply(applier, [item(FARMING, "business")])
    clock.now += 59.9
    await apply(applier, [item(FARMING, "business")])
    assert counter.calls == 1
    clock.now += 0.2
    await apply(applier, [item(FARMING, "business")])
    assert counter.calls == 2


async def test_a_change_made_elsewhere_is_seen_when_the_ttl_ends_not_before(db):
    entry = await add_entry(db)
    clock = FakeClock()
    applier = applier_of(db, clock, GLOSSARY_CACHE_SECONDS=30)
    assert (await apply(applier, [item(FARMING, "business")])).results["a"].text == "farming"
    async with db.sessionmaker() as session:
        await session.execute(update(GlossaryEntry).where(GlossaryEntry.id == entry.id).values(status="rejected"))
        await session.commit()
    assert (await apply(applier, [item(FARMING, "business")])).results["a"].text == "farming"
    clock.now += 31
    assert (await apply(applier, [item(FARMING, "business")])).results["a"].text == "business"


async def test_ttl_zero_means_no_cache(db):
    await add_entry(db)
    counter = CountingSessionmaker(db.sessionmaker)
    applier = DbGlossaryApplier(counter, make_settings(GLOSSARY_CACHE_SECONDS=0), clock=FakeClock())
    for _ in range(3):
        await apply(applier, [item(FARMING, "business")])
    assert counter.calls == 3


async def test_the_cache_is_per_tenant(db):
    await add_entry(db)
    await add_entry(db, tenant="t2", english_term="water", native_term="ನೀರು", also_ok=[], wrong_english=["rain"])
    counter = CountingSessionmaker(db.sessionmaker)
    applier = DbGlossaryApplier(counter, make_settings(GLOSSARY_CACHE_SECONDS=60), clock=FakeClock())
    assert (await apply(applier, [item(FARMING, "business")], tenant="t1")).results["a"].text == "farming"
    assert (await apply(applier, [item("ನೀರು", "rain")], tenant="t2")).results["a"].text == "water"
    assert counter.calls == 2
    applier.invalidate("t2")
    await apply(applier, [item(FARMING, "business")], tenant="t1")
    assert counter.calls == 2
    await apply(applier, [item("ನೀರು", "rain")], tenant="t2")
    assert counter.calls == 3


async def test_invalidate_drops_the_cache_of_the_tenant(db):
    entry = await add_entry(db)
    applier = applier_of(db, GLOSSARY_CACHE_SECONDS=600)
    assert (await apply(applier, [item(FARMING, "business")])).results["a"].text == "farming"
    async with db.sessionmaker() as session:
        await session.execute(update(GlossaryEntry).where(GlossaryEntry.id == entry.id).values(status="rejected"))
        await session.commit()
    applier.invalidate("t1")
    assert (await apply(applier, [item(FARMING, "business")])).results["a"].text == "business"


async def test_a_load_that_overlapped_an_invalidation_is_not_kept(db):
    await add_entry(db)
    holder: dict[str, DbGlossaryApplier] = {}
    counter = CountingSessionmaker(db.sessionmaker, hook=lambda: holder["applier"].invalidate("t1"))
    applier = DbGlossaryApplier(counter, make_settings(GLOSSARY_CACHE_SECONDS=600), clock=FakeClock())
    holder["applier"] = applier
    await apply(applier, [item(FARMING, "business")])
    assert counter.calls == 1
    await apply(applier, [item(FARMING, "business")])
    assert counter.calls == 2                                  # the first load was not cached because a change happened during it
    await apply(applier, [item(FARMING, "business")])
    assert counter.calls == 2


# ------------------------------------------------------------------ invalidation by the routes of the same process
async def test_a_change_through_the_api_is_seen_at_once_by_the_applier_of_the_app(db):
    app = build_app(db.sessionmaker)
    applier = app.state.glossary_applier
    assert isinstance(applier, DbGlossaryApplier)
    async with client_for(app, "t1") as client:
        entry = await create_entry(client, status="ready")
        assert (await apply(applier, [item(FARMING, "business")])).results["a"].text == "farming"          # now cached (60 s)
        await client.patch(f"/v1/glossary/entries/{entry['id']}", json={"status": "rejected"})
        assert (await apply(applier, [item(FARMING, "business")])).results["a"].text == "business"
        await client.patch(f"/v1/glossary/entries/{entry['id']}", json={"status": "draft"})
        await client.patch(f"/v1/glossary/entries/{entry['id']}", json={"wrong_english": ["trade"]})
        await client.patch(f"/v1/glossary/entries/{entry['id']}", json={"status": "ready"})
        assert (await apply(applier, [item(FARMING, "business")])).results["a"].status == "needs_review"
        assert (await apply(applier, [item(FARMING, "trade")])).results["a"].text == "farming"


async def test_create_delete_and_confirm_through_the_api_invalidate_too(db):
    app = build_app(db.sessionmaker)
    applier = app.state.glossary_applier
    async with client_for(app, "t1") as client:
        assert (await apply(applier, [item(FARMING, "business")])).results["a"].text == "business"         # empty list is cached
        entry = await create_entry(client, status="ready")
        assert (await apply(applier, [item(FARMING, "business")])).results["a"].text == "farming"
        export_id = (await client.get("/v1/glossary/export", params={"format": "json"})).headers["x-export-id"]
        before = (await apply(applier, [item(FARMING, "business")])).version
        await client.post("/v1/glossary/export/confirm", json={"export_id": export_id})
        after = (await apply(applier, [item(FARMING, "business")])).version
        assert version_time(after) > version_time(before)
        await client.patch(f"/v1/glossary/entries/{entry['id']}", json={"status": "rejected"})
        assert (await apply(applier, [item(FARMING, "business")])).results["a"].text == "business"
        await client.delete(f"/v1/glossary/entries/{entry['id']}")
        assert (await apply(applier, [item(FARMING, "business")])).version is None


async def test_a_refused_change_does_not_drop_the_cache(db):
    counter = CountingSessionmaker(db.sessionmaker)
    applier = DbGlossaryApplier(counter, make_settings(GLOSSARY_CACHE_SECONDS=60), clock=FakeClock())
    app = build_app(db.sessionmaker, glossary_applier=applier)
    async with client_for(app, "t1") as client:
        entry = await create_entry(client, status="ready")
        await apply(applier, [item(FARMING, "business")])
        assert (await client.patch(f"/v1/glossary/entries/{entry['id']}", json={"native_term": "ಕೃಷಿ"})).status_code == 409
        assert (await client.delete(f"/v1/glossary/entries/{entry['id']}")).status_code == 409
        await apply(applier, [item(FARMING, "business")])
        assert counter.calls == 1


async def test_the_change_of_one_tenant_keeps_the_cache_of_the_other(db):
    counter = CountingSessionmaker(db.sessionmaker)
    applier = DbGlossaryApplier(counter, make_settings(GLOSSARY_CACHE_SECONDS=60), clock=FakeClock())
    app = build_app(db.sessionmaker, glossary_applier=applier)
    async with client_for(app, "t1") as one, client_for(app, "t2") as two:
        await create_entry(one, status="ready")
        await apply(applier, [item(FARMING, "business")], tenant="t1")
        await create_entry(two, status="ready")
        await apply(applier, [item(FARMING, "business")], tenant="t1")
        assert counter.calls == 1


# ------------------------------------------------------------------ big jobs run in a thread, small ones inline
class ThreadSpy:
    def __init__(self, monkeypatch) -> None:
        import translation_service.glossary.apply as module
        self.calls = 0
        real = module.asyncio.to_thread

        async def spy(func, *args, **kwargs):
            self.calls += 1
            return await real(func, *args, **kwargs)

        monkeypatch.setattr(module.asyncio, "to_thread", spy)


def many_items(count: int) -> list[GlossaryInput]:
    outputs = ["I do business", "Agriculture and business", "nothing to see", "Business first, business later"]
    return [item(f"{FARMING} {index}", outputs[index % 4], str(index)) for index in range(count)]


async def test_a_small_job_runs_inline_and_a_big_one_in_a_thread_with_identical_results(db, monkeypatch):
    await add_entry(db)
    spy = ThreadSpy(monkeypatch)
    items = many_items(40)
    inline = await DbGlossaryApplier(db.sessionmaker, make_settings(), clock=FakeClock(), inline_work_limit=1000).apply(
        tenant_id="t1", mode="replace", source_language="kn", items=items)
    assert spy.calls == 0
    threaded = await DbGlossaryApplier(db.sessionmaker, make_settings(), clock=FakeClock(), inline_work_limit=0).apply(
        tenant_id="t1", mode="replace", source_language="kn", items=items)
    assert spy.calls == 1
    assert threaded == inline
    assert {r.text for r in inline.results.values()} >= {"I do farming", "Agriculture and business", "nothing to see"}


async def test_the_threshold_is_items_times_entries(db, monkeypatch):
    await add_entry(db)
    await add_entry(db, english_term="water", native_term="ನೀರು", also_ok=[], wrong_english=["rain"])
    spy = ThreadSpy(monkeypatch)
    applier = DbGlossaryApplier(db.sessionmaker, make_settings(), clock=FakeClock(), inline_work_limit=20)
    await applier.apply(tenant_id="t1", mode="flag", source_language="kn", items=many_items(10))     # 10 x 2 = 20: not above the limit
    assert spy.calls == 0
    await applier.apply(tenant_id="t1", mode="flag", source_language="kn", items=many_items(11))     # 22
    assert spy.calls == 1

