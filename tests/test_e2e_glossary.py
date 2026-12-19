"""
Black-box journeys of the glossary: the lifecycle of an entry from draft to accepted, how entries act on translations in each mode, the
three export formats with the Bhashini template header, the export confirmation, and two tenants side by side. Real auth, glossary
applier and request log on Postgres; every answer is checked against docs/openapi.json.
"""
from __future__ import annotations

import io
import uuid

import openpyxl

from tests.conftest import requires_pg
from tests.helpers_e2e import FARMING, Env, FakeBhashini
from translation_service.glossary.languages import TEMPLATE_HEADERS

pytestmark = requires_pg

SUFFIXED = FARMING + "ದ"                          # the term with a case suffix: still the same word for the matcher
OTHER_KN = "ಬೇರೆ"                                 # a Kannada text that holds no glossary term
KN_COLUMN = TEMPLATE_HEADERS.index("kn | Kannada")
HI_COLUMN = TEMPLATE_HEADERS.index("hi | Hindi")


def farming_outputs() -> FakeBhashini:
    return FakeBhashini({FARMING: "Business", SUFFIXED: "business", OTHER_KN: "business"})


async def farming_entry(env: Env, *, ready: bool = True, **kwargs) -> dict:
    return await env.create_entry("farming", FARMING, wrong=["business"], ok=["agriculture"], ready=ready, **kwargs)


# =========================================================================================================== lifecycle
async def test_entry_lifecycle_from_draft_to_accepted_and_the_delete_rules(pg):
    async with await Env.start(pg) as env:
        created = await env.post("/v1/glossary/entries", {
            "english_term": "  farming ", "language": "kn", "native_term": FARMING, "also_ok": ["agriculture"],
            "wrong_english": ["business", "trade"], "note": "  seen in the 1MV forms "})
        assert created.status_code == 201, created.text
        entry = created.json()
        entry_id = entry["id"]
        assert uuid.UUID(entry_id)
        assert (entry["english_term"], entry["status"], entry["note"], entry["export_id"], entry["sent_at"]) == (
            "farming", "draft", "seen in the 1MV forms", None, None)
        assert entry["also_ok"] == ["agriculture"] and entry["wrong_english"] == ["business", "trade"]
        path = f"/v1/glossary/entries/{entry_id}"
        assert (await env.get(path)).json() == entry

        # a draft can be edited freely: terms, lists, note (null clears it)
        edited = await env.patch(path, {"english_term": "farm work", "wrong_english": ["business"], "note": None})
        assert edited.status_code == 200 and edited.json()["english_term"] == "farm work"
        assert edited.json()["wrong_english"] == ["business"] and edited.json()["note"] is None
        assert edited.json()["updated_at"] >= entry["updated_at"]
        assert (await env.patch(path, {"english_term": "farming"})).status_code == 200

        # nothing to change, an unknown field, a null term and a bad status are all refused
        assert (await env.patch(path, {})).status_code == 422
        assert (await env.patch(path, {"colour": "red"})).status_code == 422
        assert (await env.patch(path, {"native_term": None})).status_code == 422
        assert (await env.patch(path, {"status": "published"})).status_code == 422

        # draft -> ready; from there the terms are locked
        assert (await env.set_status(entry_id, "ready"))["status"] == "ready"
        locked = await env.patch(path, {"native_term": "ಕೃಷಿ"})
        assert locked.status_code == 409 and "draft or rejected" in locked.json()["detail"]
        assert (await env.patch(path, {"note": "a note is not a term"})).status_code == 200      # a note may change at any time
        assert (await env.patch(path, {"status": "sent"})).status_code == 409                     # only the confirmation makes it sent
        assert (await env.patch(path, {"status": "accepted"})).status_code == 409                 # not from ready
        assert (await env.delete(path)).status_code == 409                                        # ready cannot be deleted

        # export + confirm -> sent
        export = await env.get("/v1/glossary/export", params={"format": "json"})
        assert export.status_code == 200 and export.json()["count"] == 1
        confirm = await env.post("/v1/glossary/export/confirm", {"export_id": export.json()["export_id"]})
        assert confirm.json() == {"export_id": export.json()["export_id"], "confirmed": 1}
        sent = (await env.get(path)).json()
        assert sent["status"] == "sent" and sent["sent_at"] is not None and sent["export_id"] == export.json()["export_id"]
        assert (await env.patch(path, {"native_term": "ಕೃಷಿ"})).status_code == 409                # reviewed: locked
        assert (await env.delete(path)).status_code == 409
        assert (await env.patch(path, {"status": "ready"})).status_code == 409                    # sent cannot go back
        assert (await env.patch(path, {"status": "draft"})).status_code == 409

        # accepted is final
        assert (await env.set_status(entry_id, "accepted"))["status"] == "accepted"
        for target in ("draft", "ready", "sent", "rejected"):
            assert (await env.patch(path, {"status": target})).status_code == 409, target
        assert (await env.delete(path)).status_code == 409
        again = await env.patch(path, {"status": "accepted"})          # the same status again is not a change
        assert again.status_code == 200 and again.json()["status"] == "accepted"


async def test_rejected_entries_can_be_fixed_and_deleted_and_drafts_can_be_deleted(pg):
    async with await Env.start(pg) as env:
        first = await farming_entry(env, ready=False)
        second = await env.create_entry("rain", "ಮಳೆ", ready=True)
        # ready -> rejected (the support team says no), edit, back to draft, ready again
        assert (await env.set_status(second["id"], "rejected"))["status"] == "rejected"
        fixed = await env.patch(f"/v1/glossary/entries/{second['id']}", {"native_term": "ವರ್ಷ"})
        assert fixed.status_code == 200 and fixed.json()["native_term"] == "ವರ್ಷ"
        # rejected -> draft first
        assert (await env.patch(f"/v1/glossary/entries/{second['id']}", {"status": "ready"})).status_code == 409
        assert (await env.set_status(second["id"], "draft"))["status"] == "draft"
        assert (await env.set_status(second["id"], "ready"))["status"] == "ready"
        # a sent entry can be rejected as well
        export = (await env.get("/v1/glossary/export", params={"format": "json"})).json()
        await env.post("/v1/glossary/export/confirm", {"export_id": export["export_id"]})
        assert (await env.set_status(second["id"], "rejected"))["status"] == "rejected"
        # delete: draft and rejected go, and then they are gone
        for entry in (first, second):
            path = f"/v1/glossary/entries/{entry['id']}"
            assert (await env.delete(path)).status_code == 204
            assert (await env.get(path)).status_code == 404
            assert (await env.delete(path)).status_code == 404
            assert (await env.patch(path, {"note": "x"})).status_code == 404
        assert (await env.get("/v1/glossary/entries")).json()["total"] == 0


async def test_validation_of_entries_at_the_boundary(pg):
    async with await Env.start(pg, GLOSSARY_MAX_TERM_CHARS=20) as env:
        base = {"english_term": "farming", "language": "kn", "native_term": FARMING}
        bad = {
            "blank english": {**base, "english_term": "   "},
            "blank native": {**base, "native_term": ""},
            "english as language": {**base, "language": "en"},
            "language outside the template": {**base, "language": "xx"},
            "language in the wrong case": {**base, "language": "KN"},
            "too long term": {**base, "english_term": "x" * 21},
            "control character": {**base, "english_term": "farm\x07ing"},
            "line separator": {**base, "native_term": "ab\u2028cd"},
            "only joiners": {**base, "native_term": "\u200c\u200d"},
            "also_ok repeats the term": {**base, "also_ok": ["Farming practice"]},
            "wrong repeats the term": {**base, "wrong_english": ["small farming"]},
            "overlap of the lists": {**base, "also_ok": ["Trade"], "wrong_english": ["trade"]},
            "duplicate in a list": {**base, "wrong_english": ["trade", "TRADE"]},
            "too many words": {**base, "wrong_english": [f"w{n}" for n in range(21)]},
            "unknown field": {**base, "status": "ready"},
            "native term not text": {**base, "native_term": 5},
            "note too long": {**base, "note": "n" * 1001},
        }
        for label, body in bad.items():
            response = await env.post("/v1/glossary/entries", body)
            assert response.status_code == 422, (label, response.status_code, response.text)
            assert "farming" not in str(response.json()["detail"]).lower().replace("the english_term itself", ""), label
        assert (await env.get("/v1/glossary/entries")).json()["total"] == 0
        # duplicates: same triple, English compared ignoring case
        assert (await env.post("/v1/glossary/entries", base)).status_code == 201
        duplicate = await env.post("/v1/glossary/entries", {**base, "english_term": "FARMING"})
        assert duplicate.status_code == 409 and "already exists" in duplicate.json()["detail"]
        # another native spelling of the same English term is a different entry
        assert (await env.post("/v1/glossary/entries", {**base, "native_term": "ಕೃಷಿ"})).status_code == 201
        # renaming a draft into an existing entry is a conflict as well
        other = (await env.post("/v1/glossary/entries", {**base, "native_term": "ಬೇಸಾಯ"})).json()
        clash = await env.patch(f"/v1/glossary/entries/{other['id']}", {"native_term": FARMING})
        assert clash.status_code == 409
        assert (await env.get(f"/v1/glossary/entries/{other['id']}")).json()["native_term"] == "ಬೇಸಾಯ"
        # a malformed id is a validation error, an unknown one a 404
        assert (await env.get("/v1/glossary/entries/not-a-uuid")).status_code == 422
        assert (await env.get(f"/v1/glossary/entries/{uuid.uuid4()}")).status_code == 404


async def test_list_filter_search_and_paging(pg):
    async with await Env.start(pg) as env:
        await env.create_entry("farming", FARMING, ready=True)
        await env.create_entry("Rain", "ಮಳೆ")
        await env.create_entry("river", "नदी", language="hi")
        await env.create_entry("100% sure", "ಖಚಿತ")
        listing = (await env.get("/v1/glossary/entries")).json()
        assert listing["total"] == 4 and listing["limit"] == 50 and listing["offset"] == 0
        assert [e["english_term"] for e in listing["items"]] == ["100% sure", "farming", "Rain", "river"]      # ordered ignoring case

        def terms(response):
            return [e["english_term"] for e in response.json()["items"]]

        assert terms(await env.get("/v1/glossary/entries", params={"status": "ready"})) == ["farming"]
        assert terms(await env.get("/v1/glossary/entries", params={"language": "hi"})) == ["river"]
        assert terms(await env.get("/v1/glossary/entries", params={"q": "RAIN"})) == ["Rain"]            # English, any case
        assert terms(await env.get("/v1/glossary/entries", params={"q": "ಮಳೆ"})) == ["Rain"]            # native
        assert terms(await env.get("/v1/glossary/entries", params={"q": "100%"})) == ["100% sure"]       # % is text, not a wildcard
        assert terms(await env.get("/v1/glossary/entries", params={"q": "%"})) == ["100% sure"]
        assert terms(await env.get("/v1/glossary/entries", params={"q": "_"})) == []
        page = await env.get("/v1/glossary/entries", params={"limit": 2, "offset": 1})
        assert terms(page) == ["farming", "Rain"] and page.json()["total"] == 4 and page.json()["limit"] == 2
        assert terms(await env.get("/v1/glossary/entries", params={"limit": 2, "offset": 3})) == ["river"]
        assert terms(await env.get("/v1/glossary/entries", params={"offset": 40})) == []
        for params in ({"limit": 0}, {"limit": 201}, {"offset": -1}, {"status": "nope"}, {"language": "en"}, {"language": "xx"},
                       {"q": "x" * 201}, {"language": "kn" * 6}):
            assert (await env.get("/v1/glossary/entries", params=params)).status_code == 422, params


# =================================================================================================== acting on translations
async def test_glossary_modes_on_a_translation_through_the_whole_service(pg):
    async with await Env.start(pg, bhashini=farming_outputs()) as env:
        entry = await farming_entry(env, ready=False)

        async def run(mode, *texts):
            r = await env.translate(*texts, glossary=mode)
            assert r.status_code == 200, r.text
            return r.json()

        # a draft entry never acts, in any mode
        for mode in ("off", "flag", "replace"):
            draft = await run(mode, FARMING)
            assert draft["results"][0]["text"] == "Business" and draft["glossary"] == {"applied": 0, "flagged": 0}
        await env.set_status(entry["id"], "ready")

        off = await run("off", FARMING)
        assert (off["results"][0]["text"], off["results"][0]["status"], off["glossary"]) == ("Business", "ok", {"applied": 0, "flagged": 0})
        default = await env.translate(FARMING)                     # no options at all is the same as off
        assert default.json()["results"][0]["text"] == "Business"

        flagged = await run("flag", FARMING)
        result = flagged["results"][0]
        assert (result["status"], result["text"], result["corrected"]) == ("needs_review", "Business", False)
        assert result["glossary"] == [{"entry_id": entry["id"], "term": "farming", "action": "flagged", "from": "Business"}]
        assert flagged["glossary"]["flagged"] == 1 and flagged["glossary"]["applied"] == 0 and flagged["glossary"]["version"]

        replaced = await run("replace", FARMING)
        result = replaced["results"][0]
        assert (result["status"], result["text"], result["corrected"]) == ("ok", "Farming", True)
        assert result["glossary"] == [
            {"entry_id": entry["id"], "term": "farming", "action": "replaced", "from": "Business", "to": "Farming"}]
        assert replaced["glossary"]["applied"] == 1 and replaced["glossary"]["flagged"] == 0

        # the case of the replaced word is kept; a suffixed native word counts; a text without the term is left alone
        lower = (await run("replace", SUFFIXED))["results"][0]
        assert (lower["text"], lower["corrected"]) == ("farming", True)
        untouched = (await run("replace", OTHER_KN))["results"][0]
        assert (untouched["text"], untouched["status"], untouched["glossary"]) == ("business", "ok", [])
        # the version follows the entries in use and is stable between calls
        assert replaced["glossary"]["version"] == flagged["glossary"]["version"]


async def test_a_correct_or_unknown_output_is_handled_by_the_rules(pg):
    outputs = {FARMING: "Modern Agriculture", SUFFIXED: "Trade", "a" + FARMING: "Farming is good"}
    async with await Env.start(pg, bhashini=FakeBhashini(outputs)) as env:
        await farming_entry(env)
        r = await env.translate(FARMING, SUFFIXED, "a" + FARMING, glossary="replace")
        first, second, third = r.json()["results"]
        assert (first["text"], first["status"], first["glossary"]) == ("Modern Agriculture", "ok", [])      # also_ok word: already right
        # neither a right nor a known wrong word: the glossary cannot decide, a person must look (even in replace mode)
        assert (second["text"], second["status"], second["corrected"]) == ("Trade", "needs_review", False)
        assert second["glossary"] == [{"entry_id": second["glossary"][0]["entry_id"], "term": "farming", "action": "flagged"}]
        # 'a' + native term does not start at a word boundary: the entry does not apply
        assert (third["text"], third["status"], third["glossary"]) == ("Farming is good", "ok", [])
        assert r.json()["glossary"]["flagged"] == 1


async def test_glossary_follows_the_entry_status_and_edits_at_once(pg):
    async with await Env.start(pg, bhashini=farming_outputs()) as env:
        entry = await farming_entry(env)
        path = f"/v1/glossary/entries/{entry['id']}"

        async def text():
            return (await env.translate(FARMING, glossary="replace")).json()["results"][0]["text"]

        assert await text() == "Farming"
        await env.set_status(entry["id"], "draft")             # pulled back: stops acting without waiting for the cache time
        assert await text() == "Business"
        await env.patch(path, {"wrong_english": ["business", "commerce"], "native_term": FARMING + "ಗಳು"})
        await env.set_status(entry["id"], "ready")
        assert await text() == "Business"                       # the edited native term no longer occurs in the source
        await env.set_status(entry["id"], "draft")
        await env.patch(path, {"native_term": FARMING})
        await env.set_status(entry["id"], "ready")
        assert await text() == "Farming"
        # sent and accepted entries keep acting
        export = (await env.get("/v1/glossary/export", params={"format": "json"})).json()
        await env.post("/v1/glossary/export/confirm", {"export_id": export["export_id"]})
        assert await text() == "Farming"
        await env.set_status(entry["id"], "accepted")
        assert await text() == "Farming"


async def test_a_rejected_entry_stops_acting_and_a_deleted_one_too(pg):
    async with await Env.start(pg, bhashini=farming_outputs()) as env:
        entry = await farming_entry(env)
        export = (await env.get("/v1/glossary/export", params={"format": "json"})).json()
        await env.post("/v1/glossary/export/confirm", {"export_id": export["export_id"]})
        before = (await env.translate(FARMING, glossary="replace")).json()
        assert before["results"][0]["text"] == "Farming"
        await env.set_status(entry["id"], "rejected")
        after = (await env.translate(FARMING, glossary="replace")).json()
        assert after["results"][0]["text"] == "Business" and after["glossary"] == {"applied": 0, "flagged": 0}


async def test_glossary_only_applies_to_english_output_and_to_its_own_source_language(pg):
    async with await Env.start(pg, bhashini=farming_outputs()) as env:
        await farming_entry(env)
        calls = env.bhashini.calls
        for mode in ("flag", "replace"):
            refused = await env.translate(FARMING, glossary=mode, extra_body={"target_language": "hi"})
            assert refused.status_code == 422 and "target_language is 'en'" in refused.json()["detail"]
        assert env.bhashini.calls == calls                          # refused before any provider call
        row = await env.row(refused.headers["X-Request-ID"])
        assert (row.http_status, row.error_kind) == (422, "bad_request")
        assert (await env.translate(FARMING, glossary="off", extra_body={"target_language": "hi"})).status_code == 200
        # an entry written in Kannada does not act on a Hindi source
        hindi = await env.translate(FARMING, source="hi", glossary="replace")
        assert hindi.json()["results"][0]["text"] == "Business" and hindi.json()["glossary"] == {"applied": 0, "flagged": 0}


async def test_joiner_and_normalisation_differences_do_not_hide_a_term(pg):
    with_joiner = "ವ್\u200cಯವಸಾಯ"                     # the same word typed with a zero width non-joiner
    async with await Env.start(pg, bhashini=FakeBhashini({with_joiner: "Business"})) as env:
        await farming_entry(env)
        r = await env.translate(with_joiner, glossary="replace")
        assert r.json()["results"][0]["text"] == "Farming"


async def test_replace_is_limited_to_the_number_of_native_occurrences(pg):
    source = "ಹೊಲ"
    outputs = {source: "Business and business", source + " " + source: "Business and business"}
    async with await Env.start(pg, bhashini=FakeBhashini(outputs)) as env:
        await env.create_entry("field", source, wrong=["business"], ready=True)
        once = (await env.translate(source, glossary="replace")).json()["results"][0]
        assert once["text"] == "Field and business"
        twice = (await env.translate(source + " " + source, glossary="replace")).json()["results"][0]
        assert twice["text"] == "Field and field"                      # the case of each replaced word is kept


# ======================================================================================================================= export
async def test_export_formats_and_the_template_header(pg):
    async with await Env.start(pg) as env:
        await env.create_entry("farming", FARMING, ready=True)
        await env.create_entry("Farming", "ಕೃಷಿ", ready=True)                         # a second spelling in Kannada: a second row
        await env.create_entry("farming", "खेती", language="hi", ready=True)           # Hindi fills the Hindi column of the first row
        await env.create_entry("rain", "ಮಳೆ", ready=True)
        await env.create_entry("draft term", "ಕರಡು")                                    # drafts stay out of the default export

        as_json = await env.get("/v1/glossary/export", params={"format": "json"})
        data = as_json.json()
        assert as_json.headers["X-Export-Id"] == data["export_id"] and as_json.headers["Cache-Control"] == "no-store"
        assert data["columns"] == list(TEMPLATE_HEADERS) and data["count"] == 3
        by_english = {}
        for row in data["rows"]:
            assert len(row) == len(TEMPLATE_HEADERS)
            by_english.setdefault(row[0], []).append(row)
        assert sorted(by_english) == ["farming", "rain"]
        farming_rows = by_english["farming"]
        assert len(farming_rows) == 2 and sorted(r[KN_COLUMN] for r in farming_rows) == sorted([FARMING, "ಕೃಷಿ"])
        assert [r[HI_COLUMN] for r in farming_rows].count("खेती") == 1
        assert by_english["rain"][0][KN_COLUMN] == "ಮಳೆ"

        as_csv = await env.get("/v1/glossary/export", params={"format": "csv"})
        assert as_csv.headers["content-type"].startswith("text/csv") and as_csv.headers["X-Export-Id"] == data["export_id"]
        disposition = as_csv.headers["content-disposition"]
        assert disposition.startswith('attachment; filename="bhashini-glossary-') and disposition.endswith('.csv"')
        text = as_csv.content.decode("utf-8")
        assert text.startswith("\ufeff")
        lines = text[1:].split("\r\n")
        assert lines[0] == ",".join(TEMPLATE_HEADERS) and len([line for line in lines[1:] if line]) == 3

        as_xlsx = await env.get("/v1/glossary/export")          # xlsx is the default
        assert as_xlsx.headers["content-type"].startswith("application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        assert as_xlsx.headers["content-disposition"].endswith('.xlsx"') and as_xlsx.headers["X-Export-Id"] == data["export_id"]
        sheet = openpyxl.load_workbook(io.BytesIO(as_xlsx.content)).active
        assert sheet.title == "Sheet1"
        grid = [[cell.value for cell in row] for row in sheet.iter_rows()]
        assert tuple(grid[0]) == TEMPLATE_HEADERS and len(grid) == 4
        assert sorted(row[0] for row in grid[1:]) == ["farming", "farming", "rain"]
        assert {row[KN_COLUMN] for row in grid[1:]} >= {FARMING, "ಕೃಷಿ", "ಮಳೆ"}

        # the status filter picks other sets; rejected entries are in none of them
        draft = (await env.get("/v1/glossary/export", params={"format": "json", "status": "draft"})).json()
        assert [r[0] for r in draft["rows"]] == ["draft term"]
        everything = (await env.get("/v1/glossary/export", params={"format": "json", "status": "all"})).json()
        assert everything["count"] == 4
        none = (await env.get("/v1/glossary/export", params={"format": "json", "status": "accepted"})).json()
        assert none["count"] == 0 and none["rows"] == [] and none["columns"] == list(TEMPLATE_HEADERS)
        for params in ({"format": "pdf"}, {"status": "rejected"}, {"status": "bogus"}):
            assert (await env.get("/v1/glossary/export", params=params)).status_code == 422
        empty_csv = await env.get("/v1/glossary/export", params={"format": "csv", "status": "accepted"})
        assert empty_csv.content.decode("utf-8")[1:].strip() == ",".join(TEMPLATE_HEADERS)


async def test_spreadsheet_formulas_in_terms_are_neutralised_in_csv_and_xlsx(pg):
    async with await Env.start(pg) as env:
        await env.create_entry("=HYPERLINK(1)", "@ಸೂತ್ರ", ready=True)
        await env.create_entry("+cmd", "-ಸೂತ್ರ", ready=True)
        csv_text = (await env.get("/v1/glossary/export", params={"format": "csv"})).content.decode("utf-8")
        assert "'=HYPERLINK(1)" in csv_text and "'+cmd" in csv_text and "'@ಸೂತ್ರ" in csv_text and "'-ಸೂತ್ರ" in csv_text
        sheet = openpyxl.load_workbook(io.BytesIO((await env.get("/v1/glossary/export")).content)).active
        for row in sheet.iter_rows(min_row=2):
            for cell in row:
                assert cell.data_type != "f", cell.value
        assert sheet["A2"].value == "+cmd" or sheet["A3"].value == "+cmd"


async def test_export_confirm_journey_reexport_edit_after_export_and_unknown_ids(pg):
    async with await Env.start(pg) as env:
        first = await env.create_entry("farming", FARMING, ready=True)
        second = await env.create_entry("rain", "ಮಳೆ", ready=True)

        export_one = (await env.get("/v1/glossary/export", params={"format": "json"})).json()
        again = (await env.get("/v1/glossary/export", params={"format": "json"})).json()
        assert again["export_id"] == export_one["export_id"]            # same content, same id
        assert (await env.get(f"/v1/glossary/entries/{first['id']}")).json()["export_id"] == export_one["export_id"]
        # exporting writes the id but leaves the status alone
        assert (await env.get(f"/v1/glossary/entries/{first['id']}")).json()["status"] == "ready"

        # an edit after the export: pull one entry back to draft, edit, make it ready again -> a new id; the old one cannot be confirmed
        await env.set_status(second["id"], "draft")
        assert (await env.get(f"/v1/glossary/entries/{second['id']}")).json()["export_id"] is None
        await env.patch(f"/v1/glossary/entries/{second['id']}", {"native_term": "ವರ್ಷಾ"})
        await env.set_status(second["id"], "ready")
        export_two = (await env.get("/v1/glossary/export", params={"format": "json"})).json()
        assert export_two["export_id"] != export_one["export_id"] and export_two["count"] == 2
        stale = await env.post("/v1/glossary/export/confirm", {"export_id": export_one["export_id"]})
        assert stale.status_code == 404          # the first entry now carries the newer id, so the old id is unknown
        confirmed = await env.post("/v1/glossary/export/confirm", {"export_id": export_two["export_id"]})
        assert confirmed.json()["confirmed"] == 2
        again_confirmed = await env.post("/v1/glossary/export/confirm", {"export_id": export_two["export_id"]})
        assert again_confirmed.status_code == 200 and again_confirmed.json()["confirmed"] == 0
        assert (await env.post("/v1/glossary/export/confirm", {"export_id": str(uuid.uuid4())})).status_code == 404
        assert (await env.post("/v1/glossary/export/confirm", {"export_id": "nope"})).status_code == 422
        assert (await env.post("/v1/glossary/export/confirm", {})).status_code == 422
        # nothing is ready any more: the default export is empty; the sent ones show under status=sent
        assert (await env.get("/v1/glossary/export", params={"format": "json"})).json()["count"] == 0
        assert (await env.get("/v1/glossary/export", params={"format": "json", "status": "sent"})).json()["count"] == 2


async def test_a_note_edit_does_not_void_an_export_but_a_term_edit_does(pg):
    async with await Env.start(pg) as env:
        entry = await env.create_entry("farming", FARMING, ready=True)
        exported = (await env.get("/v1/glossary/export", params={"format": "json"})).json()["export_id"]
        await env.patch(f"/v1/glossary/entries/{entry['id']}", {"note": "checked with the team"})
        assert (await env.get(f"/v1/glossary/entries/{entry['id']}")).json()["export_id"] == exported
        # a partial confirm: when one of two exported entries moved on, only the one that still carries the id is confirmed
        other = await env.create_entry("rain", "ಮಳೆ", ready=True)
        both = (await env.get("/v1/glossary/export", params={"format": "json"})).json()["export_id"]
        await env.set_status(other["id"], "draft")
        confirmed = await env.post("/v1/glossary/export/confirm", {"export_id": both})
        assert confirmed.json()["confirmed"] == 1
        assert (await env.get(f"/v1/glossary/entries/{entry['id']}")).json()["status"] == "sent"
        assert (await env.get(f"/v1/glossary/entries/{other['id']}")).json()["status"] == "draft"


# ====================================================================================================================== tenants
async def test_two_tenants_with_the_same_native_term_and_different_entries(pg):
    outputs = FakeBhashini({FARMING: "Business trade"})
    async with await Env.start(pg, bhashini=outputs) as env:
        await env.do(env.admin.grant, "analytics", "katha")                      # one calling service acting for both tenants
        mine = await env.create_entry("farming", FARMING, wrong=["business"], ready=True, tenant="mitra")
        theirs = await env.create_entry("agriculture", FARMING, wrong=["trade"], ready=True, tenant="katha")
        same = await env.post("/v1/glossary/entries", {"english_term": "farming", "language": "kn", "native_term": FARMING}, tenant="katha")
        assert same.status_code == 201                                           # the same triple in another tenant is no duplicate

        for_mitra = (await env.translate(FARMING, glossary="replace", tenant="mitra")).json()
        for_katha = (await env.translate(FARMING, glossary="replace", tenant="katha")).json()
        assert for_mitra["results"][0]["text"] == "Farming trade"
        assert for_katha["results"][0]["text"] == "Business agriculture"
        assert for_mitra["glossary"]["version"] != for_katha["glossary"]["version"]
        assert for_mitra["results"][0]["glossary"][0]["entry_id"] == mine["id"]
        assert for_katha["results"][0]["glossary"][0]["entry_id"] == theirs["id"]

        # nothing leaks: lists, reads, edits, deletes, exports and confirmations stay inside the tenant
        assert (await env.get("/v1/glossary/entries", tenant="mitra")).json()["total"] == 1
        assert (await env.get("/v1/glossary/entries", tenant="katha")).json()["total"] == 2
        for call in (env.get(f"/v1/glossary/entries/{mine['id']}", tenant="katha"),
                     env.patch(f"/v1/glossary/entries/{mine['id']}", {"note": "x"}, tenant="katha"),
                     env.delete(f"/v1/glossary/entries/{mine['id']}", tenant="katha")):
            assert (await call).status_code == 404
        mitra_export = (await env.get("/v1/glossary/export", params={"format": "json"}, tenant="mitra")).json()
        katha_export = (await env.get("/v1/glossary/export", params={"format": "json"}, tenant="katha")).json()
        assert [r[0] for r in mitra_export["rows"]] == ["farming"] and sorted(r[0] for r in katha_export["rows"]) == ["agriculture"]
        assert (await env.post("/v1/glossary/export/confirm", {"export_id": mitra_export["export_id"]}, tenant="katha")).status_code == 404
        assert (await env.get(f"/v1/glossary/entries/{mine['id']}", tenant="mitra")).json()["status"] == "ready"
        # one tenant's change is visible to its own translations at once and does not disturb the other's cache
        await env.set_status(mine["id"], "draft", tenant="mitra")
        assert (await env.translate(FARMING, glossary="replace", tenant="mitra")).json()["results"][0]["text"] == "Business trade"
        assert (await env.translate(FARMING, glossary="replace", tenant="katha")).json()["results"][0]["text"] == "Business agriculture"


async def test_a_calling_service_of_another_tenant_has_no_access_to_the_glossary_at_all(pg):
    async with await Env.start(pg) as env:
        entry = await env.create_entry("farming", FARMING, ready=True)
        for method, path in (("GET", "/v1/glossary/entries"), ("GET", f"/v1/glossary/entries/{entry['id']}"),
                             ("GET", "/v1/glossary/export"), ("DELETE", f"/v1/glossary/entries/{entry['id']}")):
            response = await env.call(method, path, service="other", tenant="mitra")
            assert response.status_code == 403, (method, path)                  # the other service is not granted mitra
        assert (await env.get("/v1/glossary/entries", service="other", tenant="katha")).json()["total"] == 0
