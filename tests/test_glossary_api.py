"""The entries routes on a real Postgres (opt-in, see conftest): validation, duplicates, status rules, paging and tenant isolation."""
from __future__ import annotations

import datetime as dt
import unicodedata
import uuid

import pytest
from sqlalchemy import select, update

from tests.helpers_glossary import FARMING, add_tenants, build_app, client_for, create_entry, entry_payload
from translation_service.db.models import GlossaryEntry
from translation_service.glossary.service import ALLOWED_TRANSITIONS

pytestmark = pytest.mark.pg

STATUSES = ("draft", "ready", "sent", "accepted", "rejected")

def parse_utc(text: str) -> dt.datetime:
    """ISO 8601 with a trailing Z; Python 3.10's fromisoformat does not accept the Z."""
    return dt.datetime.fromisoformat(text.replace("Z", "+00:00"))


@pytest.fixture
async def env(pg):
    await add_tenants(pg.sessionmaker, "t1", "t2")
    app = build_app(pg.sessionmaker)
    async with client_for(app, "t1") as client:
        yield client, app, pg


async def force_status(pg, entry_id: str, status: str) -> None:
    async with pg.sessionmaker() as session:
        await session.execute(update(GlossaryEntry).where(GlossaryEntry.id == uuid.UUID(entry_id)).values(status=status))
        await session.commit()


async def stored(pg, entry_id: str) -> GlossaryEntry:
    async with pg.sessionmaker() as session:
        return (await session.execute(select(GlossaryEntry).where(GlossaryEntry.id == uuid.UUID(entry_id)))).scalar_one()


# ------------------------------------------------------------------ create
async def test_create_returns_201_and_a_draft_with_the_fields(env):
    client, _, _ = env
    response = await client.post("/v1/glossary/entries", json=entry_payload())
    assert response.status_code == 201
    body = response.json()
    assert body["english_term"] == "farming"
    assert body["language"] == "kn"
    assert body["native_term"] == FARMING
    assert body["also_ok"] == ["agriculture", "cultivation"]
    assert body["wrong_english"] == ["business"]
    assert body["note"] == "Bhashini returns business"
    assert body["status"] == "draft"
    assert body["export_id"] is None and body["sent_at"] is None
    assert body["created_at"] == body["updated_at"]
    assert uuid.UUID(body["id"])
    assert "tenant_id" not in body


async def test_create_defaults_the_lists_and_note(env):
    client, _, _ = env
    body = (await client.post("/v1/glossary/entries", json={"english_term": "water", "language": "hi", "native_term": "पानी"})).json()
    assert (body["also_ok"], body["wrong_english"], body["note"]) == ([], [], None)


async def test_create_trims_the_terms_and_normalises_the_native_term(env):
    client, _, _ = env
    decomposed = unicodedata.normalize("NFD", "é")
    body = (await client.post("/v1/glossary/entries", json=entry_payload(
        english_term="  Farming ", native_term=decomposed + " ", also_ok=[" agriculture "]))).json()
    assert body["english_term"] == "Farming"
    assert body["native_term"] == "é"
    assert body["also_ok"] == ["agriculture"]


async def test_a_blank_note_is_stored_as_no_note(env):
    client, _, _ = env
    assert (await client.post("/v1/glossary/entries", json=entry_payload(note="   "))).json()["note"] is None


@pytest.mark.parametrize("overrides, fragment", [
    ({"english_term": "  "}, "english_term must not be empty"),
    ({"native_term": ""}, "native_term must not be empty"),
    ({"english_term": "a" * 101}, "english_term must be at most 100"),
    ({"native_term": FARMING * 20}, "native_term must be at most 100"),
    ({"english_term": "far\x00ming"}, "control characters"),
    ({"language": "en"}, "must not be 'en'"),
    ({"language": "xx"}, "template languages"),
    ({"also_ok": ["a"] * 2}, "repeat a word"),
    ({"also_ok": [f"w{i}" for i in range(21)]}, "at most 20 items"),
    ({"also_ok": ["Farming"]}, "english_term itself"),
    ({"wrong_english": ["farming season"]}, "english_term itself"),
    ({"also_ok": ["business"], "wrong_english": ["Business"]}, "wrong_english must not repeat"),
    ({"note": "n" * 1001}, "note must be at most"),
])
async def test_create_refuses_a_bad_entry_with_422_and_nothing_is_stored(env, overrides, fragment):
    client, _, pg = env
    response = await client.post("/v1/glossary/entries", json=entry_payload(**overrides))
    assert response.status_code == 422
    assert fragment in str(response.json()["detail"])
    assert (await client.get("/v1/glossary/entries")).json()["total"] == 0


async def test_create_refuses_an_unknown_field_and_a_missing_one(env):
    client, _, _ = env
    assert (await client.post("/v1/glossary/entries", json=entry_payload(status="ready"))).status_code == 422
    assert (await client.post("/v1/glossary/entries", json={"english_term": "x", "language": "kn"})).status_code == 422


async def test_the_status_of_a_new_entry_cannot_be_chosen(env):
    client, _, _ = env
    assert (await client.post("/v1/glossary/entries", json=entry_payload(status="accepted"))).status_code == 422


async def test_a_duplicate_is_409_with_the_id_of_the_existing_entry(env):
    client, _, _ = env
    first = await create_entry(client)
    again = await client.post("/v1/glossary/entries", json=entry_payload())
    assert again.status_code == 409
    assert first["id"] in again.json()["detail"]
    assert (await client.get("/v1/glossary/entries")).json()["total"] == 1


async def test_a_duplicate_ignores_the_case_of_the_english_term_but_not_the_native_term_or_language(env):
    client, _, _ = env
    first = await create_entry(client)
    upper = await client.post("/v1/glossary/entries", json=entry_payload(english_term="FARMING"))
    assert upper.status_code == 409 and first["id"] in upper.json()["detail"]
    assert (await client.post("/v1/glossary/entries", json=entry_payload(native_term="ಕೃಷಿ"))).status_code == 201
    assert (await client.post("/v1/glossary/entries", json=entry_payload(language="hi"))).status_code == 201


async def test_the_same_native_term_typed_in_another_unicode_form_is_a_duplicate(env):
    client, _, _ = env
    composed = "é"
    first = await create_entry(client, english_term="x", language="hi", native_term=composed)
    again = await client.post("/v1/glossary/entries", json=entry_payload(
        english_term="x", language="hi", native_term=unicodedata.normalize("NFD", composed)))
    assert again.status_code == 409 and first["id"] in again.json()["detail"]


async def test_two_tenants_can_hold_the_same_entry(env):
    client, app, _ = env
    await create_entry(client)
    async with client_for(app, "t2") as other:
        assert (await other.post("/v1/glossary/entries", json=entry_payload())).status_code == 201


# ------------------------------------------------------------------ get and list
async def test_get_returns_the_entry_and_404_for_an_unknown_id(env):
    client, _, _ = env
    entry = await create_entry(client)
    got = await client.get(f"/v1/glossary/entries/{entry['id']}")
    assert got.status_code == 200 and got.json() == entry
    assert (await client.get(f"/v1/glossary/entries/{uuid.uuid4()}")).status_code == 404


async def test_a_malformed_id_is_422(env):
    client, _, _ = env
    assert (await client.get("/v1/glossary/entries/not-a-uuid")).status_code == 422


async def test_list_is_ordered_by_english_term_then_language_and_pages_are_stable(env):
    client, _, _ = env
    for term, language, native in [("water", "kn", "ನೀರು"), ("Apple", "kn", "ಸೇಬು"), ("farming", "kn", FARMING),
                                   ("farming", "hi", "खेती"), ("apple", "hi", "सेब")]:
        await create_entry(client, english_term=term, language=language, native_term=native, also_ok=[], wrong_english=[])
    everything = (await client.get("/v1/glossary/entries")).json()
    assert [(e["english_term"], e["language"]) for e in everything["items"]] == [
        ("apple", "hi"), ("Apple", "kn"), ("farming", "hi"), ("farming", "kn"), ("water", "kn")]
    assert everything["total"] == 5 and everything["limit"] == 50 and everything["offset"] == 0
    pages = []
    for offset in (0, 2, 4):
        page = (await client.get("/v1/glossary/entries", params={"limit": 2, "offset": offset})).json()
        assert page["total"] == 5 and page["limit"] == 2 and page["offset"] == offset
        pages += [e["id"] for e in page["items"]]
    assert pages == [e["id"] for e in everything["items"]]
    assert (await client.get("/v1/glossary/entries", params={"limit": 2, "offset": 10})).json()["items"] == []


@pytest.mark.parametrize("params", [{"limit": 0}, {"limit": 201}, {"offset": -1}, {"status": "bogus"}, {"language": "xx"}])
async def test_list_refuses_bad_parameters(env, params):
    client, _, _ = env
    assert (await client.get("/v1/glossary/entries", params=params)).status_code == 422


async def test_list_filters_by_status_language_and_text(env):
    client, _, pg = env
    farming = await create_entry(client, status="ready")
    water = await create_entry(client, english_term="water", native_term="ನೀರು", also_ok=[], wrong_english=[])
    hindi = await create_entry(client, english_term="Rainwater", language="hi", native_term="बारिश", also_ok=[], wrong_english=[])

    async def ids(**params):
        return sorted(e["id"] for e in (await client.get("/v1/glossary/entries", params=params)).json()["items"])

    assert await ids(status="ready") == [farming["id"]]
    assert await ids(status="draft") == sorted([water["id"], hindi["id"]])
    assert await ids(status="sent") == []
    assert await ids(language="hi") == [hindi["id"]]
    assert await ids(q="WATER") == sorted([water["id"], hindi["id"]])
    assert await ids(q="ನೀರ") == [water["id"]]
    assert await ids(q="बारिश", language="hi") == [hindi["id"]]
    assert await ids(q="water", language="kn", status="draft") == [water["id"]]
    assert await ids(q="   ") == sorted([farming["id"], water["id"], hindi["id"]])


async def test_list_treats_percent_and_underscore_in_q_as_plain_characters(env):
    client, _, _ = env
    await create_entry(client, english_term="100% sure", native_term="ಖಚಿತ", also_ok=[], wrong_english=[])
    await create_entry(client, english_term="plain", native_term="ಸರಳ", also_ok=[], wrong_english=[])
    assert (await client.get("/v1/glossary/entries", params={"q": "%"})).json()["total"] == 1
    assert (await client.get("/v1/glossary/entries", params={"q": "_"})).json()["total"] == 0


# ------------------------------------------------------------------ update
async def test_patch_changes_the_terms_of_a_draft_and_updated_at_moves(env):
    client, _, pg = env
    entry = await create_entry(client)
    response = await client.patch(f"/v1/glossary/entries/{entry['id']}", json={
        "english_term": "Farm work", "native_term": "ಕೃಷಿ", "language": "hi", "also_ok": ["agriculture"], "wrong_english": ["job"]})
    assert response.status_code == 200
    body = response.json()
    assert (body["english_term"], body["native_term"], body["language"]) == ("Farm work", "ಕೃಷಿ", "hi")
    assert (body["also_ok"], body["wrong_english"]) == (["agriculture"], ["job"])
    assert body["created_at"] == entry["created_at"]
    assert parse_utc(body["updated_at"]) > parse_utc(entry["updated_at"])
    assert (await client.get(f"/v1/glossary/entries/{entry['id']}")).json() == body


async def test_patch_validates_like_create(env):
    client, _, _ = env
    entry = await create_entry(client)
    url = f"/v1/glossary/entries/{entry['id']}"
    for body in ({"english_term": " "}, {"language": "en"}, {"native_term": "x" * 101}, {"also_ok": ["business"]},
                 {"wrong_english": ["farming"]}, {"english_term": "business"}):
        response = await client.patch(url, json=body)
        assert response.status_code == 422, body
    assert (await client.get(url)).json() == entry


async def test_changing_the_english_term_rechecks_the_lists_against_it(env):
    client, _, _ = env
    entry = await create_entry(client)
    response = await client.patch(f"/v1/glossary/entries/{entry['id']}", json={"english_term": "agriculture"})
    assert response.status_code == 422
    assert "english_term itself" in response.json()["detail"]


@pytest.mark.parametrize("body", [{}, {"english_term": None}, {"also_ok": None}, {"status": None}, {"unknown": 1}, {"status": "bogus"}])
async def test_patch_refuses_an_empty_body_null_terms_and_unknown_values(env, body):
    client, _, _ = env
    entry = await create_entry(client)
    assert (await client.patch(f"/v1/glossary/entries/{entry['id']}", json=body)).status_code == 422


async def test_the_note_can_be_set_and_cleared_with_null(env):
    client, _, _ = env
    entry = await create_entry(client)
    url = f"/v1/glossary/entries/{entry['id']}"
    assert (await client.patch(url, json={"note": "new note"})).json()["note"] == "new note"
    assert (await client.patch(url, json={"note": None})).json()["note"] is None


@pytest.mark.parametrize("status", ["ready", "sent", "accepted"])
async def test_terms_cannot_be_edited_after_review_but_the_note_can(env, status):
    client, _, pg = env
    entry = await create_entry(client)
    await force_status(pg, entry["id"], status)
    url = f"/v1/glossary/entries/{entry['id']}"
    for body in ({"english_term": "tilling"}, {"native_term": "ಕೃಷಿ"}, {"language": "hi"}, {"also_ok": []}, {"wrong_english": []}):
        response = await client.patch(url, json=body)
        assert response.status_code == 409, body
        assert "draft or rejected" in response.json()["detail"]
    ok = await client.patch(url, json={"note": "reviewed by Asha"})
    assert ok.status_code == 200 and ok.json()["note"] == "reviewed by Asha"
    assert ok.json()["native_term"] == FARMING


async def test_terms_of_a_rejected_entry_can_be_edited_and_it_stays_rejected(env):
    client, _, _ = env
    entry = await create_entry(client, status="rejected")
    response = await client.patch(f"/v1/glossary/entries/{entry['id']}", json={"native_term": "ಕೃಷಿ"})
    assert response.status_code == 200
    assert response.json()["status"] == "rejected" and response.json()["native_term"] == "ಕೃಷಿ"


async def test_sending_the_same_values_again_is_not_a_change(env):
    client, _, pg = env
    entry = await create_entry(client, status="ready")
    response = await client.patch(f"/v1/glossary/entries/{entry['id']}", json={
        "english_term": entry["english_term"], "native_term": entry["native_term"], "status": "ready", "also_ok": entry["also_ok"]})
    assert response.status_code == 200
    assert response.json() == entry


async def test_a_patch_that_changes_nothing_leaves_updated_at_alone(env):
    client, _, _ = env
    entry = await create_entry(client)
    body = (await client.patch(f"/v1/glossary/entries/{entry['id']}", json={"note": entry["note"]})).json()
    assert body["updated_at"] == entry["updated_at"]


async def test_a_patch_into_an_existing_entry_is_409_with_its_id(env):
    client, _, _ = env
    other = await create_entry(client, native_term="ಕೃಷಿ")
    entry = await create_entry(client)
    response = await client.patch(f"/v1/glossary/entries/{entry['id']}", json={"native_term": "ಕೃಷಿ"})
    assert response.status_code == 409 and other["id"] in response.json()["detail"]
    assert (await client.get(f"/v1/glossary/entries/{entry['id']}")).json()["native_term"] == FARMING


async def test_every_status_pair_follows_the_transition_table(env):
    client, _, pg = env
    counter = 0
    for current in STATUSES:
        for target in STATUSES:
            counter += 1
            entry = await create_entry(client, english_term=f"term{counter}", native_term=f"ಪದ{counter}", also_ok=[], wrong_english=[])
            await force_status(pg, entry["id"], current)
            response = await client.patch(f"/v1/glossary/entries/{entry['id']}", json={"status": target})
            allowed = target == current or target in ALLOWED_TRANSITIONS[current]
            assert response.status_code == (200 if allowed else 409), (current, target, response.text)
            expected = target if allowed else current
            assert (await stored(pg, entry["id"])).status == expected


def test_the_transition_table_is_the_one_of_the_plan():
    assert {k: set(v) for k, v in ALLOWED_TRANSITIONS.items()} == {
        "draft": {"ready", "rejected"}, "ready": {"draft", "rejected"}, "sent": {"accepted", "rejected"},
        "rejected": {"draft"}, "accepted": set()}


async def test_sent_cannot_be_set_through_patch_from_any_status(env):
    client, _, pg = env
    for index, current in enumerate(STATUSES):
        entry = await create_entry(client, english_term=f"s{index}", native_term=f"ಪ{index}", also_ok=[], wrong_english=[])
        await force_status(pg, entry["id"], current)
        response = await client.patch(f"/v1/glossary/entries/{entry['id']}", json={"status": "sent"})
        if current != "sent":
            assert response.status_code == 409 and "export is confirmed" in response.json()["detail"]
    assert (await stored(pg, entry["id"])).sent_at is None


async def test_a_status_walk_with_a_term_edit_in_between(env):
    client, _, _ = env
    entry = await create_entry(client)
    url = f"/v1/glossary/entries/{entry['id']}"
    assert (await client.patch(url, json={"status": "ready"})).json()["status"] == "ready"
    assert (await client.patch(url, json={"native_term": "ಕೃಷಿ"})).status_code == 409
    assert (await client.patch(url, json={"status": "draft"})).json()["status"] == "draft"
    assert (await client.patch(url, json={"native_term": "ಕೃಷಿ"})).status_code == 200
    assert (await client.patch(url, json={"status": "ready"})).json()["native_term"] == "ಕೃಷಿ"


async def test_a_term_edit_together_with_a_move_out_of_draft_is_allowed_because_the_entry_is_still_draft_when_checked(env):
    client, _, _ = env
    entry = await create_entry(client)
    response = await client.patch(f"/v1/glossary/entries/{entry['id']}", json={"native_term": "ಕೃಷಿ", "status": "ready"})
    assert response.status_code == 200
    assert (response.json()["status"], response.json()["native_term"]) == ("ready", "ಕೃಷಿ")


async def test_a_term_edit_together_with_ready_to_draft_is_refused_as_the_entry_is_still_ready(env):
    client, _, _ = env
    entry = await create_entry(client, status="ready")
    response = await client.patch(f"/v1/glossary/entries/{entry['id']}", json={"native_term": "ಕೃಷಿ", "status": "draft"})
    assert response.status_code == 409
    assert (await client.get(f"/v1/glossary/entries/{entry['id']}")).json()["status"] == "ready"


# ------------------------------------------------------------------ delete
@pytest.mark.parametrize("status", ["draft", "rejected"])
async def test_a_draft_or_rejected_entry_can_be_deleted(env, status):
    client, _, _ = env
    entry = await create_entry(client, status=status)
    assert (await client.delete(f"/v1/glossary/entries/{entry['id']}")).status_code == 204
    assert (await client.get(f"/v1/glossary/entries/{entry['id']}")).status_code == 404
    assert (await client.delete(f"/v1/glossary/entries/{entry['id']}")).status_code == 404


@pytest.mark.parametrize("status", ["ready", "sent", "accepted"])
async def test_a_reviewed_entry_cannot_be_deleted(env, status):
    client, _, pg = env
    entry = await create_entry(client)
    await force_status(pg, entry["id"], status)
    response = await client.delete(f"/v1/glossary/entries/{entry['id']}")
    assert response.status_code == 409
    assert (await client.get(f"/v1/glossary/entries/{entry['id']}")).status_code == 200


async def test_a_deleted_entry_can_be_created_again(env):
    client, _, _ = env
    entry = await create_entry(client)
    await client.delete(f"/v1/glossary/entries/{entry['id']}")
    assert (await client.post("/v1/glossary/entries", json=entry_payload())).status_code == 201


# ------------------------------------------------------------------ tenant isolation
async def test_another_tenant_sees_nothing_and_every_route_answers_404_not_403(env):
    client, app, pg = env
    entry = await create_entry(client, status="ready")
    url = f"/v1/glossary/entries/{entry['id']}"
    async with client_for(app, "t2") as other:
        assert (await other.get(url)).status_code == 404
        assert (await other.patch(url, json={"note": "mine now"})).status_code == 404
        assert (await other.patch(url, json={"status": "draft"})).status_code == 404
        assert (await other.delete(url)).status_code == 404
        listing = (await other.get("/v1/glossary/entries")).json()
        assert listing["total"] == 0 and listing["items"] == []
        assert (await other.get("/v1/glossary/entries", params={"q": "farming"})).json()["total"] == 0
    untouched = await stored(pg, entry["id"])
    assert (untouched.note, untouched.status, untouched.tenant_id) == (entry["note"], "ready", "t1")
    assert (await client.get(url)).json() == entry


async def test_a_404_of_another_tenants_entry_is_the_same_answer_as_for_an_unknown_id(env):
    client, app, _ = env
    entry = await create_entry(client)
    async with client_for(app, "t2") as other:
        foreign = await other.get(f"/v1/glossary/entries/{entry['id']}")
        unknown = await other.get(f"/v1/glossary/entries/{uuid.uuid4()}")
    assert (foreign.status_code, foreign.json()) == (unknown.status_code, unknown.json())


async def test_a_duplicate_check_never_reveals_another_tenants_entry(env):
    client, app, _ = env
    mine = await create_entry(client)
    async with client_for(app, "t2") as other:
        created = await other.post("/v1/glossary/entries", json=entry_payload())
    assert created.status_code == 201
    assert created.json()["id"] != mine["id"]


# ------------------------------------------------------------------ characters that used to be a 500
def raw_json(**fields) -> dict:
    """A request body whose JSON escapes spell code points a Python str can hold but the database cannot (sent as raw bytes)."""
    parts = ", ".join(f'"{key}": {value}' for key, value in fields.items())
    return {"content": ("{" + parts + "}").encode("utf-8"), "headers": {"content-type": "application/json"}}


@pytest.mark.parametrize("field, value", [
    ("english_term", '"\\ud800"'), ("native_term", '"a\\udfffb"'), ("also_ok", '["ok", "\\ud800"]'), ("wrong_english", '["\\ud800"]'),
    ("note", '"\\ud800"'), ("english_term", '"a\\uffffb"'), ("native_term", '"\\ufdd0"'), ("note", '"\\ufffe"'),
    ("also_ok", '["\\ufdef"]')])
async def test_a_lone_surrogate_or_noncharacter_is_422_not_500(env, field, value):
    client, _, _ = env
    fields = {"english_term": '"farming"', "language": '"kn"', "native_term": f'"{FARMING}"', field: value}
    response = await client.post("/v1/glossary/entries", **raw_json(**fields))
    assert response.status_code == 422, response.text
    assert (await client.get("/v1/glossary/entries")).json()["total"] == 0


async def test_a_lone_surrogate_in_a_patch_is_422_and_changes_nothing(env):
    client, _, _ = env
    entry = await create_entry(client)
    url = f"/v1/glossary/entries/{entry['id']}"
    for field, value in (("native_term", '"\\ud800"'), ("note", '"x\\ud800"'), ("wrong_english", '["\\ud800"]')):
        assert (await client.patch(url, **raw_json(**{field: value}))).status_code == 422
    assert (await client.get(url)).json() == entry


@pytest.mark.parametrize("q", ["%00", "a%00b", "a%09b", "a%1fb", "%7f", "%EF%BF%BF"])
async def test_q_with_a_control_character_or_noncharacter_is_422_not_500(env, q):
    client, _, _ = env
    assert (await client.get(f"/v1/glossary/entries?q={q}")).status_code == 422


async def test_a_blank_or_ordinary_q_still_works(env):
    client, _, _ = env
    await create_entry(client)
    assert (await client.get("/v1/glossary/entries?q=%20%20")).json()["total"] == 1
    assert (await client.get("/v1/glossary/entries?q=farm")).json()["total"] == 1


# ------------------------------------------------------------------ sent_at
async def send(client, entry_id: str) -> dict:
    export_id = (await client.get("/v1/glossary/export", params={"format": "json"})).headers["x-export-id"]
    assert (await client.post("/v1/glossary/export/confirm", json={"export_id": export_id})).json()["confirmed"] == 1
    return (await client.get(f"/v1/glossary/entries/{entry_id}")).json()


async def test_sent_at_is_cleared_when_an_entry_leaves_sent_for_rejected_and_comes_back(env):
    client, _, _ = env
    entry = await create_entry(client, status="ready")
    url = f"/v1/glossary/entries/{entry['id']}"
    sent = await send(client, entry["id"])
    assert sent["status"] == "sent" and sent["sent_at"] is not None
    rejected = (await client.patch(url, json={"status": "rejected"})).json()
    assert (rejected["status"], rejected["sent_at"]) == ("rejected", None)
    await client.patch(url, json={"status": "draft"})
    ready = (await client.patch(url, json={"status": "ready"})).json()
    assert (ready["status"], ready["sent_at"]) == ("ready", None)
    resent = await send(client, entry["id"])
    assert resent["sent_at"] is not None


async def test_sent_at_stays_when_a_sent_entry_is_accepted(env):
    client, _, _ = env
    entry = await create_entry(client, status="ready")
    sent = await send(client, entry["id"])
    accepted = (await client.patch(f"/v1/glossary/entries/{entry['id']}", json={"status": "accepted"})).json()
    assert accepted["status"] == "accepted" and accepted["sent_at"] == sent["sent_at"]


# ------------------------------------------------------------------ input the database would reject is refused before it gets there
@pytest.mark.parametrize("query", [
    "offset=1000000000000000000000000000000", "offset=10000001", "offset=99999999999", "limit=99999999999999999999", "limit=201",
    "language=%00", "language=" + "k" * 500, "status=%00", "q=" + "%00" * 3, "limit=1e3", "offset=-1"])
async def test_listing_parameters_the_database_cannot_take_are_422(env, query):
    client, _, _ = env
    assert (await client.get(f"/v1/glossary/entries?{query}")).status_code == 422


async def test_the_largest_accepted_offset_is_fine(env):
    client, _, _ = env
    response = await client.get("/v1/glossary/entries?offset=10000000&limit=200")
    assert response.status_code == 200 and response.json()["items"] == []


@pytest.mark.parametrize("method", ["get", "patch", "delete"])
@pytest.mark.parametrize("entry_id", ["not-a-uuid", "%00", "1" * 400, "00000000-0000-0000-0000-00000000000g", "-1"])
async def test_a_malformed_entry_id_is_422_on_every_route(env, method, entry_id):
    client, _, _ = env
    kwargs = {"json": {"note": "x"}} if method == "patch" else {}
    assert (await getattr(client, method)(f"/v1/glossary/entries/{entry_id}", **kwargs)).status_code == 422


@pytest.mark.parametrize("field, value", [
    ("english_term", "a\u0000b"), ("native_term", "a\u0000b"), ("language", "k\u0000"), ("language", "k" * 5000),
    ("english_term", "x" * 100_000), ("note", "a\u0000b"), ("note", "n" * 100_000)])
async def test_nul_and_over_long_strings_in_the_body_are_422(env, field, value):
    client, _, _ = env
    body = entry_payload()
    body[field] = value
    assert (await client.post("/v1/glossary/entries", json=body)).status_code == 422
    for key in ("also_ok", "wrong_english"):
        assert (await client.post("/v1/glossary/entries", json=entry_payload(**{key: ["a\u0000b"]}))).status_code == 422


async def test_nul_and_malformed_values_in_a_patch_and_in_the_confirmation_are_422(env):
    client, _, _ = env
    entry = await create_entry(client)
    url = f"/v1/glossary/entries/{entry['id']}"
    for body in ({"native_term": "a\u0000"}, {"note": "\u0000"}, {"language": "\u0000"}, {"status": "\u0000"}, {"also_ok": ["\u0000"]}):
        assert (await client.patch(url, json=body)).status_code == 422, body
    for body in ({"export_id": "\u0000"}, {"export_id": "1" * 500}, {"export_id": 5}, {"export_id": None}):
        assert (await client.post("/v1/glossary/export/confirm", json=body)).status_code == 422, body
    assert (await client.get(url)).json() == entry


@pytest.mark.parametrize("query", ["format=%00", "status=%00", "format=" + "x" * 500])
async def test_export_parameters_with_bad_values_are_422(env, query):
    client, _, _ = env
    assert (await client.get(f"/v1/glossary/export?{query}")).status_code == 422

