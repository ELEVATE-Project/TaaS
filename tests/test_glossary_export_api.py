"""Export and confirm on a real Postgres: formats, export ids, the sent transition, limits and tenant isolation."""
from __future__ import annotations

import csv
import datetime as dt
import io
import uuid

import pytest
from openpyxl import load_workbook
from sqlalchemy import select, text

from tests.conftest import make_settings
from tests.helpers_glossary import FARMING, add_tenants, build_app, client_for, create_entry
from translation_service.db.models import GlossaryEntry
from translation_service.glossary.export import XLSX_MEDIA_TYPE
from translation_service.glossary.languages import ENTRY_LANGUAGES, TEMPLATE_HEADERS

pytestmark = pytest.mark.pg


@pytest.fixture
async def env(pg):
    await add_tenants(pg.sessionmaker, "t1", "t2")
    app = build_app(pg.sessionmaker)
    async with client_for(app, "t1") as client:
        yield client, app, pg


async def rows_of(client, **params) -> tuple[dict, list]:
    response = await client.get("/v1/glossary/export", params={"format": "json", **params})
    assert response.status_code == 200, response.text
    return response.json(), response.json()["rows"]


async def entries_in_db(pg, tenant: str = "t1") -> dict[str, GlossaryEntry]:
    async with pg.sessionmaker() as session:
        found = (await session.execute(select(GlossaryEntry).where(GlossaryEntry.tenant_id == tenant))).scalars().all()
    return {e.id.hex: e for e in found}


def col(code: str) -> int:
    return 1 + ENTRY_LANGUAGES.index(code)


async def three_entries(client):
    await create_entry(client, status="ready")                                                    # farming kn
    await create_entry(client, status="ready", language="hi", native_term="खेती")                 # farming hi
    await create_entry(client, status="ready", english_term="water", native_term="ನೀರು", also_ok=[], wrong_english=[])


# ------------------------------------------------------------------ formats
async def test_xlsx_is_the_default_format_and_status(env):
    client, _, _ = env
    await three_entries(client)
    await create_entry(client, english_term="draftterm", native_term="ಡ")                          # a draft: not in the default export
    response = await client.get("/v1/glossary/export")
    assert response.status_code == 200
    assert response.headers["content-type"] == XLSX_MEDIA_TYPE
    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%d")
    assert response.headers["content-disposition"] == f'attachment; filename="bhashini-glossary-{stamp}.xlsx"'
    sheet = load_workbook(io.BytesIO(response.content))["Sheet1"]
    assert [c.value for c in sheet[1]] == list(TEMPLATE_HEADERS)
    body = [[c.value for c in row] for row in sheet.iter_rows(min_row=2)]
    assert [r[0] for r in body] == ["farming", "water"]
    assert body[0][col("kn")] == FARMING and body[0][col("hi")] == "खेती"
    assert body[1][col("kn")] == "ನೀರು" and body[1][col("hi")] is None


async def test_xlsx_has_only_sheet1(env):
    client, _, _ = env
    await three_entries(client)
    assert load_workbook(io.BytesIO((await client.get("/v1/glossary/export", params={"format": "xlsx"})).content)).sheetnames == ["Sheet1"]


async def test_csv_is_utf8_with_a_bom_and_a_filename(env):
    client, _, _ = env
    await three_entries(client)
    response = await client.get("/v1/glossary/export", params={"format": "csv"})
    assert response.headers["content-type"].startswith("text/csv")
    assert response.headers["content-disposition"].endswith('.csv"')
    assert response.content.startswith(b"\xef\xbb\xbf")
    parsed = list(csv.reader(io.StringIO(response.content.decode("utf-8-sig"))))
    assert parsed[0] == list(TEMPLATE_HEADERS)
    assert [r[0] for r in parsed[1:]] == ["farming", "water"]
    assert parsed[1][col("kn")] == FARMING


async def test_json_has_the_columns_count_rows_and_export_id(env):
    client, _, _ = env
    await three_entries(client)
    response = await client.get("/v1/glossary/export", params={"format": "json"})
    body = response.json()
    assert set(body) == {"export_id", "count", "columns", "rows"}
    assert body["columns"] == list(TEMPLATE_HEADERS)
    assert body["count"] == 2 == len(body["rows"])
    assert all(len(row) == 23 for row in body["rows"])
    assert body["export_id"] == response.headers["x-export-id"]
    assert uuid.UUID(body["export_id"])


async def test_csv_json_and_xlsx_carry_the_same_content(env):
    client, _, _ = env
    await three_entries(client)
    await create_entry(client, status="ready", native_term="ಕೃಷಿ")                                  # a second kn term for farming
    as_json = (await client.get("/v1/glossary/export", params={"format": "json"})).json()
    as_csv = list(csv.reader(io.StringIO((await client.get("/v1/glossary/export", params={"format": "csv"})).content.decode("utf-8-sig"))))
    sheet = load_workbook(io.BytesIO((await client.get("/v1/glossary/export")).content))["Sheet1"]
    as_xlsx = [["" if c.value is None else c.value for c in row] for row in sheet.iter_rows()]
    assert as_csv[0] == as_json["columns"] == as_xlsx[0]
    assert as_csv[1:] == as_json["rows"] == as_xlsx[1:]


async def test_several_native_terms_in_one_language_make_extra_rows(env):
    client, _, _ = env
    await three_entries(client)
    await create_entry(client, status="ready", native_term="ಕೃಷಿ")
    _, rows = await rows_of(client)
    assert [r[0] for r in rows] == ["farming", "farming", "water"]
    assert [r[col("kn")] for r in rows[:2]] == [FARMING, "ಕೃಷಿ"]
    assert [r[col("hi")] for r in rows[:2]] == ["खेती", ""]


async def test_english_terms_that_differ_only_in_case_share_a_row_and_the_first_spelling_wins(env):
    client, _, _ = env
    await create_entry(client, status="ready", english_term="Farming", also_ok=[], wrong_english=[])
    await create_entry(client, status="ready", english_term="farming", language="hi", native_term="खेती", also_ok=[], wrong_english=[])
    _, rows = await rows_of(client)
    assert len(rows) == 1 and rows[0][0] == "Farming" and rows[0][col("hi")] == "खेती"


async def test_formula_looking_terms_are_text_in_xlsx_and_quoted_in_csv(env):
    client, _, _ = env
    await create_entry(client, status="ready", english_term="=1+1", native_term="+cmd", also_ok=[], wrong_english=[])
    sheet = load_workbook(io.BytesIO((await client.get("/v1/glossary/export")).content))["Sheet1"]
    assert (sheet["A2"].value, sheet["A2"].data_type) == ("=1+1", "s")
    assert (sheet.cell(2, col("kn") + 1).value, sheet.cell(2, col("kn") + 1).data_type) == ("+cmd", "s")
    parsed = list(csv.reader(io.StringIO((await client.get("/v1/glossary/export", params={"format": "csv"})).content.decode("utf-8-sig"))))
    assert parsed[1][0] == "'=1+1" and parsed[1][col("kn")] == "'+cmd"


async def test_an_empty_export_is_a_file_with_only_the_header_row(env):
    client, _, _ = env
    body, rows = await rows_of(client)
    assert rows == [] and body["count"] == 0 and body["columns"] == list(TEMPLATE_HEADERS)
    sheet = load_workbook(io.BytesIO((await client.get("/v1/glossary/export")).content))["Sheet1"]
    assert sheet.max_row == 1


@pytest.mark.parametrize("params", [{"format": "pdf"}, {"status": "rejected"}, {"status": "bogus"}])
async def test_export_refuses_bad_parameters(env, params):
    client, _, _ = env
    assert (await client.get("/v1/glossary/export", params=params)).status_code == 422


# ------------------------------------------------------------------ status filter
async def test_the_status_filter_picks_the_entries_to_export(env):
    client, _, pg = env
    await create_entry(client, status="ready", english_term="r", native_term="ರ", also_ok=[], wrong_english=[])
    await create_entry(client, english_term="d", native_term="ಡ", also_ok=[], wrong_english=[])
    await create_entry(client, status="rejected", english_term="x", native_term="ಎಕ್ಸ", also_ok=[], wrong_english=[])
    sent = await create_entry(client, status="ready", english_term="s", native_term="ಸ", also_ok=[], wrong_english=[])
    export = await client.get("/v1/glossary/export", params={"format": "json", "status": "ready"})
    # r and s are exported and confirmed (both sent), then s is accepted: r stays sent
    assert sorted(r[0] for r in export.json()["rows"]) == ["r", "s"]
    await client.post("/v1/glossary/export/confirm", json={"export_id": export.headers["x-export-id"]})
    await client.patch(f"/v1/glossary/entries/{sent['id']}", json={"status": "accepted"})
    for status, expected in (("ready", []), ("draft", ["d"]), ("sent", ["r"]), ("accepted", ["s"]), ("all", ["d", "r", "s"])):
        _, rows = await rows_of(client, status=status)
        assert [r[0] for r in rows] == expected, status


# ------------------------------------------------------------------ export id and confirm
async def test_an_export_gives_its_entries_an_export_id_and_leaves_the_status(env):
    client, _, pg = env
    await three_entries(client)
    draft = await create_entry(client, english_term="draftterm", native_term="ಡ")
    response = await client.get("/v1/glossary/export", params={"format": "json"})
    export_id = uuid.UUID(response.headers["x-export-id"])
    stored = await entries_in_db(pg)
    exported = [e for e in stored.values() if e.export_id == export_id]
    assert len(exported) == 3 and all(e.status == "ready" for e in exported)
    assert stored[uuid.UUID(draft["id"]).hex].export_id is None
    assert all(e.sent_at is None for e in stored.values())


async def test_the_export_id_is_in_the_header_of_every_format_and_is_the_same_for_unchanged_content(env):
    client, _, _ = env
    await three_entries(client)
    ids = [(await client.get("/v1/glossary/export", params={"format": fmt})).headers["x-export-id"]
           for fmt in ("xlsx", "csv", "json", "json")]
    assert len(set(ids)) == 1 and uuid.UUID(ids[0])


async def test_the_export_id_differs_by_tenant_status_filter_and_content(env):
    client, app, _ = env
    entry = await create_entry(client, status="ready")
    first = (await client.get("/v1/glossary/export", params={"format": "json"})).headers["x-export-id"]
    async with client_for(app, "t2") as other:
        await create_entry(other, status="ready")
        assert (await other.get("/v1/glossary/export", params={"format": "json"})).headers["x-export-id"] != first
    assert (await client.get("/v1/glossary/export", params={"format": "json", "status": "all"})).headers["x-export-id"] != first
    await client.patch(f"/v1/glossary/entries/{entry['id']}", json={"note": "touched"})
    assert (await client.get("/v1/glossary/export", params={"format": "json"})).headers["x-export-id"] != first


async def test_a_second_export_of_the_same_entries_keeps_the_first_id_confirmable(env):
    client, _, _ = env
    await three_entries(client)
    first = (await client.get("/v1/glossary/export", params={"format": "xlsx"})).headers["x-export-id"]
    second = (await client.get("/v1/glossary/export", params={"format": "csv"})).headers["x-export-id"]
    assert first == second
    assert (await client.post("/v1/glossary/export/confirm", json={"export_id": first})).json()["confirmed"] == 3


async def test_an_entry_edited_after_an_export_is_not_marked_sent_by_the_old_export_id(env):
    client, _, pg = env
    changed = await create_entry(client, status="ready")
    await create_entry(client, status="ready", english_term="water", native_term="ನೀರು", also_ok=[], wrong_english=[])
    old_id = (await client.get("/v1/glossary/export", params={"format": "json"})).headers["x-export-id"]
    url = f"/v1/glossary/entries/{changed['id']}"
    await client.patch(url, json={"status": "draft"})
    await client.patch(url, json={"native_term": "ಕೃಷಿ"})
    await client.patch(url, json={"status": "ready"})
    assert (await client.get(url)).json()["export_id"] is None
    response = await client.post("/v1/glossary/export/confirm", json={"export_id": old_id})
    assert response.json()["confirmed"] == 1
    statuses = {e["english_term"]: e["status"] for e in (await client.get("/v1/glossary/entries")).json()["items"]}
    assert statuses == {"farming": "ready", "water": "sent"}
    assert (await client.get(url)).json()["native_term"] == "ಕೃಷಿ"


async def test_the_old_export_id_confirms_nothing_once_its_only_entry_changed_and_the_new_export_can_be_confirmed(env):
    client, _, _ = env
    entry = await create_entry(client, status="ready")
    old_id = (await client.get("/v1/glossary/export", params={"format": "json"})).headers["x-export-id"]
    url = f"/v1/glossary/entries/{entry['id']}"
    await client.patch(url, json={"status": "rejected"})
    await client.patch(url, json={"status": "draft"})
    await client.patch(url, json={"status": "ready"})
    assert (await client.post("/v1/glossary/export/confirm", json={"export_id": old_id})).status_code == 404
    new_id = (await client.get("/v1/glossary/export", params={"format": "json"})).headers["x-export-id"]
    assert new_id != old_id
    assert (await client.post("/v1/glossary/export/confirm", json={"export_id": new_id})).json()["confirmed"] == 1


@pytest.mark.parametrize("body, clears", [
    ({"english_term": "tilling"}, True), ({"native_term": "ಕೃಷಿ"}, True), ({"language": "hi"}, True), ({"also_ok": ["x"]}, True),
    ({"wrong_english": ["y"]}, True), ({"status": "ready"}, True), ({"status": "rejected"}, True), ({"note": "only a note"}, False)])
async def test_only_a_change_other_than_the_note_clears_the_export_id(env, body, clears):
    client, _, _ = env
    entry = await create_entry(client)                                              # a draft, so every field can be edited
    await client.get("/v1/glossary/export", params={"status": "draft"})
    url = f"/v1/glossary/entries/{entry['id']}"
    assert (await client.get(url)).json()["export_id"] is not None
    assert (await client.patch(url, json=body)).status_code == 200
    assert ((await client.get(url)).json()["export_id"] is None) is clears


async def test_exporting_does_not_change_updated_at(env):
    client, _, _ = env
    await three_entries(client)
    before = (await client.get("/v1/glossary/entries")).json()["items"]
    await client.get("/v1/glossary/export")
    assert (await client.get("/v1/glossary/entries")).json()["items"] != before                       # export_id appeared
    after = (await client.get("/v1/glossary/entries")).json()["items"]
    assert [e["updated_at"] for e in after] == [e["updated_at"] for e in before]


async def test_confirm_moves_the_exported_ready_entries_to_sent_in_one_go(env):
    client, _, pg = env
    await three_entries(client)
    export = await client.get("/v1/glossary/export", params={"format": "json"})
    export_id = export.headers["x-export-id"]
    response = await client.post("/v1/glossary/export/confirm", json={"export_id": export_id})
    assert response.status_code == 200
    assert response.json() == {"export_id": export_id, "confirmed": 3}
    entries = (await client.get("/v1/glossary/entries")).json()["items"]
    assert {e["status"] for e in entries} == {"sent"}
    assert all(e["sent_at"] is not None and e["export_id"] == export_id for e in entries)
    assert all(e["updated_at"] >= e["created_at"] for e in entries)


async def test_confirming_twice_confirms_nothing_the_second_time(env):
    client, _, _ = env
    await three_entries(client)
    export_id = (await client.get("/v1/glossary/export", params={"format": "json"})).headers["x-export-id"]
    first = await client.post("/v1/glossary/export/confirm", json={"export_id": export_id})
    sent_at = [e["sent_at"] for e in (await client.get("/v1/glossary/entries")).json()["items"]]
    second = await client.post("/v1/glossary/export/confirm", json={"export_id": export_id})
    assert (first.status_code, first.json()["confirmed"]) == (200, 3)
    assert (second.status_code, second.json()["confirmed"]) == (200, 0)
    assert [e["sent_at"] for e in (await client.get("/v1/glossary/entries")).json()["items"]] == sent_at


async def test_confirm_without_an_export_does_not_send_anything(env):
    client, _, _ = env
    await three_entries(client)
    await client.get("/v1/glossary/export")                                                            # downloaded but never confirmed
    assert {e["status"] for e in (await client.get("/v1/glossary/entries")).json()["items"]} == {"ready"}


async def test_an_unknown_export_id_is_404_and_a_malformed_one_is_422(env):
    client, _, _ = env
    await three_entries(client)
    assert (await client.post("/v1/glossary/export/confirm", json={"export_id": str(uuid.uuid4())})).status_code == 404
    assert (await client.post("/v1/glossary/export/confirm", json={"export_id": "nope"})).status_code == 422
    assert (await client.post("/v1/glossary/export/confirm", json={})).status_code == 422
    assert {e["status"] for e in (await client.get("/v1/glossary/entries")).json()["items"]} == {"ready"}


async def test_confirm_skips_entries_that_left_ready_after_the_export(env):
    client, _, _ = env
    first = await create_entry(client, status="ready", english_term="a", native_term="ಅ", also_ok=[], wrong_english=[])
    await create_entry(client, status="ready", english_term="b", native_term="ಬ", also_ok=[], wrong_english=[])
    export_id = (await client.get("/v1/glossary/export", params={"format": "json"})).headers["x-export-id"]
    await client.patch(f"/v1/glossary/entries/{first['id']}", json={"status": "rejected"})
    response = await client.post("/v1/glossary/export/confirm", json={"export_id": export_id})
    assert response.json()["confirmed"] == 1
    statuses = {e["english_term"]: e["status"] for e in (await client.get("/v1/glossary/entries")).json()["items"]}
    assert statuses == {"a": "rejected", "b": "sent"}


async def test_a_sent_entry_is_not_in_the_default_export_again(env):
    client, _, _ = env
    await three_entries(client)
    export_id = (await client.get("/v1/glossary/export", params={"format": "json"})).headers["x-export-id"]
    await client.post("/v1/glossary/export/confirm", json={"export_id": export_id})
    assert (await rows_of(client))[1] == []
    assert len((await rows_of(client, status="sent"))[1]) == 2


async def test_the_confirmation_needs_a_json_body_with_only_export_id(env):
    client, _, _ = env
    assert (await client.post("/v1/glossary/export/confirm", json={"export_id": str(uuid.uuid4()), "extra": 1})).status_code == 422


# ------------------------------------------------------------------ the row limit
async def test_an_export_over_the_row_limit_is_422_and_marks_nothing(pg):
    await add_tenants(pg.sessionmaker, "t1")
    app = build_app(pg.sessionmaker, make_settings(GLOSSARY_EXPORT_MAX_ROWS=2))
    async with client_for(app) as client:
        for index in range(3):
            await create_entry(client, status="ready", english_term=f"w{index}", native_term=f"ಪ{index}", also_ok=[], wrong_english=[])
        response = await client.get("/v1/glossary/export", params={"format": "json"})
        assert response.status_code == 422
        assert "narrower status filter" in response.json()["detail"]
        assert all(e["export_id"] is None for e in (await client.get("/v1/glossary/entries")).json()["items"])


async def test_rows_not_entries_count_against_the_limit(pg):
    await add_tenants(pg.sessionmaker, "t1")
    app = build_app(pg.sessionmaker, make_settings(GLOSSARY_EXPORT_MAX_ROWS=2))
    async with client_for(app) as client:
        for language in ("kn", "hi", "ta"):
            await create_entry(client, status="ready", language=language, native_term=f"ಪ{language}", also_ok=[], wrong_english=[])
        assert (await client.get("/v1/glossary/export", params={"format": "json"})).json()["count"] == 1


# ------------------------------------------------------------------ tenants
async def test_an_export_holds_only_the_callers_entries_and_marks_only_those(env):
    client, app, pg = env
    await three_entries(client)
    async with client_for(app, "t2") as other:
        await create_entry(other, status="ready", english_term="other", native_term="ಇತರ", also_ok=[], wrong_english=[])
        mine = await other.get("/v1/glossary/export", params={"format": "json"})
        assert [r[0] for r in mine.json()["rows"]] == ["other"]
    _, rows = await rows_of(client)
    assert [r[0] for r in rows] == ["farming", "water"]
    mine_in_db = (await entries_in_db(pg, "t1")).values()
    assert len([e for e in mine_in_db if e.export_id is not None]) == 3
    assert {e.export_id for e in mine_in_db} != {uuid.UUID(mine.headers["x-export-id"])}


async def test_another_tenant_cannot_confirm_my_export(env):
    client, app, pg = env
    await three_entries(client)
    export_id = (await client.get("/v1/glossary/export", params={"format": "json"})).headers["x-export-id"]
    async with client_for(app, "t2") as other:
        response = await other.post("/v1/glossary/export/confirm", json={"export_id": export_id})
        assert response.status_code == 404
    assert {e.status for e in (await entries_in_db(pg, "t1")).values()} == {"ready"}
    assert (await client.post("/v1/glossary/export/confirm", json={"export_id": export_id})).json()["confirmed"] == 3


async def test_another_tenants_export_leaves_my_entries_without_an_export_id(env):
    client, app, pg = env
    await three_entries(client)
    async with client_for(app, "t2") as other:
        await other.get("/v1/glossary/export")
    assert all(e.export_id is None for e in (await entries_in_db(pg, "t1")).values())


async def test_rows_that_predate_the_character_rules_do_not_turn_the_export_into_a_500(env):
    client, _, pg = env
    async with pg.sessionmaker() as session:
        await session.execute(text(
            "INSERT INTO glossary_entries (tenant_id, english_term, language, native_term, status) "
            "VALUES ('t1', 'bad' || chr(1) || 'term', 'kn', 'x' || chr(65535) || 'y', 'ready')"))
        await session.commit()
    kn = col("kn")
    for fmt in ("xlsx", "csv", "json"):
        assert (await client.get("/v1/glossary/export", params={"format": fmt})).status_code == 200, fmt
    rows = (await client.get("/v1/glossary/export", params={"format": "json"})).json()["rows"]
    assert rows[0][0] == "bad\ufffdterm" and rows[0][kn] == "x\ufffdy"
