"""API behaviours found untested by mutation testing: cache invalidation per route, tenant scoped duplicates, headers and limits."""
from __future__ import annotations

import pytest

from tests.conftest import make_settings
from tests.helpers_glossary import FARMING, add_tenants, build_app, client_for, create_entry, entry_payload
from translation_service.glossary import DbGlossaryApplier
from translation_service.glossary.apply import GlossaryInput

pytestmark = pytest.mark.pg


class CountingSessionmaker:
    def __init__(self, inner) -> None:
        self.inner = inner
        self.calls = 0

    def __call__(self):
        self.calls += 1
        return self.inner()


@pytest.fixture
async def env(pg):
    await add_tenants(pg.sessionmaker, "t1", "t2")
    counter = CountingSessionmaker(pg.sessionmaker)
    applier = DbGlossaryApplier(counter, make_settings(GLOSSARY_CACHE_SECONDS=3600), clock=lambda: 0.0)
    app = build_app(pg.sessionmaker, glossary_applier=applier)
    async with client_for(app, "t1") as client:
        yield client, app, applier, counter


async def use(applier, output: str = "business"):
    return (await applier.apply(tenant_id="t1", mode="replace", source_language="kn",
                                items=[GlossaryInput(id="a", source_text=FARMING, output_text=output)])).results["a"]


async def version_of(applier) -> str | None:
    outcome = await applier.apply(tenant_id="t1", mode="replace", source_language="kn",
                                  items=[GlossaryInput(id="a", source_text=FARMING, output_text="x")])
    return outcome.version


async def assert_reloaded_after(applier, counter) -> None:
    before = counter.calls
    await use(applier)
    assert counter.calls == before + 1, "the cache was not dropped by this change"
    await use(applier)
    assert counter.calls == before + 1, "the cache is not working at all"


# ------------------------------------------------------------------ 1. every route drops the cache of the applier
async def test_post_drops_the_cache(env):
    client, _, applier, counter = env
    await use(applier)
    assert (await client.post("/v1/glossary/entries", json=entry_payload())).status_code == 201
    await assert_reloaded_after(applier, counter)


async def test_patch_makes_the_new_state_count_at_once(env):
    client, _, applier, counter = env
    entry = await create_entry(client, status="ready")
    assert (await use(applier)).text == "farming"                        # primed, cached for an hour
    assert (await client.patch(f"/v1/glossary/entries/{entry['id']}", json={"status": "rejected"})).status_code == 200
    assert (await use(applier)).text == "business"                       # rejected entries do not act
    assert counter.calls == 2                                            # one load before the change, one after it


async def test_a_note_only_patch_also_drops_the_cache(env):
    client, _, applier, counter = env
    entry = await create_entry(client, status="ready")
    await use(applier)
    await client.patch(f"/v1/glossary/entries/{entry['id']}", json={"note": "reviewed"})
    await assert_reloaded_after(applier, counter)


async def test_delete_drops_the_cache(env):
    client, _, applier, counter = env
    entry = await create_entry(client)
    await use(applier)
    assert (await client.delete(f"/v1/glossary/entries/{entry['id']}")).status_code == 204
    await assert_reloaded_after(applier, counter)


async def test_confirm_drops_the_cache_and_changes_the_version(env):
    client, _, applier, counter = env
    await create_entry(client, status="ready")
    export_id = (await client.get("/v1/glossary/export", params={"format": "json"})).headers["x-export-id"]
    version_before = await version_of(applier)
    assert version_before is not None
    assert (await client.post("/v1/glossary/export/confirm", json={"export_id": export_id})).json()["confirmed"] == 1
    await assert_reloaded_after(applier, counter)
    assert await version_of(applier) != version_before


async def test_a_confirm_that_moved_nothing_keeps_the_cache(env):
    client, _, applier, counter = env
    await create_entry(client, status="ready")
    export_id = (await client.get("/v1/glossary/export", params={"format": "json"})).headers["x-export-id"]
    await client.post("/v1/glossary/export/confirm", json={"export_id": export_id})
    await use(applier)
    calls = counter.calls
    assert (await client.post("/v1/glossary/export/confirm", json={"export_id": export_id})).json()["confirmed"] == 0
    await use(applier)
    assert counter.calls == calls


# ------------------------------------------------------------------ 2. duplicates are looked up inside the tenant
async def test_a_duplicate_names_the_callers_entry_never_another_tenants(env):
    client, app, _, _ = env
    async with client_for(app, "t2") as other:
        theirs = await create_entry(other)
    mine = await create_entry(client)
    again = await client.post("/v1/glossary/entries", json=entry_payload())
    assert again.status_code == 409
    assert mine["id"] in again.json()["detail"]
    assert theirs["id"] not in again.json()["detail"]


async def test_a_patch_duplicate_names_the_callers_entry_never_another_tenants(env):
    client, app, _, _ = env
    async with client_for(app, "t2") as other:
        theirs = await create_entry(other, native_term="ಕೃಷಿ")
    existing = await create_entry(client, native_term="ಕೃಷಿ")
    entry = await create_entry(client)
    response = await client.patch(f"/v1/glossary/entries/{entry['id']}", json={"native_term": "ಕೃಷಿ"})
    assert response.status_code == 409
    assert existing["id"] in response.json()["detail"] and theirs["id"] not in response.json()["detail"]


# ------------------------------------------------------------------ 6. headers and the q limit
@pytest.mark.parametrize("fmt", ["xlsx", "csv", "json"])
async def test_every_export_form_says_no_store(env, fmt):
    client, _, _, _ = env
    await create_entry(client, status="ready")
    response = await client.get("/v1/glossary/export", params={"format": fmt})
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"


async def test_q_of_200_characters_is_accepted_and_201_is_refused(env):
    client, _, _, _ = env
    assert (await client.get("/v1/glossary/entries", params={"q": "q" * 200})).status_code == 200
    assert (await client.get("/v1/glossary/entries", params={"q": "q" * 201})).status_code == 422
