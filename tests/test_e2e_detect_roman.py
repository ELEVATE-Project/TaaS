"""
Black-box journeys of the two newer operations (POST /v1/transliterate-translate and POST /v1/detect-language): real auth, real glossary
applier and request log on Postgres, the real Bhashini adapter on a fake transport; every answer is checked against docs/openapi.json.
Texts are made-up words.
"""
from __future__ import annotations

import httpx

from tests.conftest import requires_pg
from tests.helpers_detect import DETECTION_MODEL, IIIT_DETECTION_MODEL, TLD_MODEL
from tests.helpers_e2e import FARMING, TRANSLATE_MODEL, TRANSLITERATE_MODEL, Env, FakeBhashini, status_answer, texts_of

pytestmark = requires_pg

ROMAN_FARMING = "vyavasaya"
ROMAN_OTHER = "bere maatu"
OTHER_KN = "ಬೇರೆ"


def roman_hook(spelled: dict[str, str], translated: dict[str, str]):
    """Answers a transliteration+translation request: each text is spelled as `spelled[text]` and that spelling is translated as
    `translated[spelling]`."""
    def hook(payload):
        if [task["taskType"] for task in payload["pipelineTasks"]] != ["transliteration", "translation"]:
            return None
        spelling = [spelled.get(text, text) for text in texts_of(payload)]
        return httpx.Response(200, json={"pipelineResponse": [
            {"output": [{"source": text, "target": [native, "other candidate"]}
                        for text, native in zip(texts_of(payload), spelling, strict=True)]},
            {"output": [{"source": native, "target": translated.get(native, f"EN:{native}")} for native in spelling]}]})
    return hook


def detect_hook(per_text: dict[str, list[dict]]):
    def hook(payload):
        if [task["taskType"] for task in payload["pipelineTasks"]] != ["txt-lang-detection"]:
            return None
        return httpx.Response(200, json={"pipelineResponse": [{"output": [
            {"source": text, "langPrediction": per_text.get(text, [{"langCode": "en", "langScore": 0.5}])}
            for text in texts_of(payload)]}]})
    return hook


def roman_body(*texts: str, **extra) -> dict:
    return {"provider": "bhashini", "model": TRANSLATE_MODEL, "transliteration_model": TRANSLITERATE_MODEL, "source_language": "kn",
            "items": [{"id": f"i{n}", "text": text} for n, text in enumerate(texts)], **extra}


def detect_body(*texts: str, **extra) -> dict:
    return {"provider": "bhashini", "model": DETECTION_MODEL,
            "items": [{"id": f"i{n}", "text": text} for n, text in enumerate(texts)], **extra}


# ============================================================================================================ transliterate-translate
async def test_romanized_text_is_spelled_translated_and_logged(pg):
    bhashini = FakeBhashini()
    bhashini.hooks.append(roman_hook({ROMAN_FARMING: FARMING}, {FARMING: "Farming"}))
    async with await Env.start(pg, bhashini=bhashini) as env:
        r = await env.post("/v1/transliterate-translate", roman_body(ROMAN_FARMING, ROMAN_OTHER, trace={"caller_trace_id": "caller-9"}))
        assert r.status_code == 200, r.text
        body = r.json()
        assert [(x["text"], x["transliterated_text"]) for x in body["results"]] == [
            ("Farming", FARMING), (f"EN:{ROMAN_OTHER}", ROMAN_OTHER)]
        assert (body["transliteration_model"], body["model"]) == (TRANSLITERATE_MODEL, TRANSLATE_MODEL)
        # one pipeline call with the two tasks
        assert env.bhashini.calls == 1
        assert [t["config"]["serviceId"] for t in env.bhashini.requests[0]["pipelineTasks"]] == [TRANSLITERATE_MODEL, TRANSLATE_MODEL]
        assert env.bhashini.auth_headers[0] is not None

        row = await env.row(body["request_id"])
        assert (row.endpoint, row.tenant_id, row.http_status, row.error_kind, row.caller_trace_id) == (
            "POST /v1/transliterate-translate", "mitra", 200, None, "caller-9")
        assert (row.provider, row.model, row.source_language, row.target_language) == ("bhashini", TRANSLATE_MODEL, "kn", "en")
        assert (row.items, row.chars, row.failed_items) == (2, len(ROMAN_FARMING) + len(ROMAN_OTHER), 0)
        looked_up = (await env.get(f"/v1/requests/{body['request_id']}")).json()
        assert looked_up["endpoint"] == "POST /v1/transliterate-translate"


async def test_the_glossary_matches_the_native_script_spelling(pg):
    bhashini = FakeBhashini()
    bhashini.hooks.append(roman_hook({ROMAN_FARMING: FARMING, ROMAN_OTHER: OTHER_KN}, {FARMING: "Business", OTHER_KN: "business"}))
    async with await Env.start(pg, bhashini=bhashini) as env:
        entry = await env.create_entry("farming", FARMING, wrong=["business"], ready=True)

        flagged = await env.post("/v1/transliterate-translate", roman_body(ROMAN_FARMING, ROMAN_OTHER, options={"glossary": "flag"}))
        first, second = flagged.json()["results"]
        # the entry holds the Kannada word: it acts on the spelling, which the Latin letters of the request never contain
        assert (first["status"], first["text"], first["transliterated_text"]) == ("needs_review", "Business", FARMING)
        assert first["glossary"] == [{"entry_id": entry["id"], "term": "farming", "action": "flagged", "from": "Business"}]
        assert (second["status"], second["text"], second["glossary"]) == ("ok", "business", [])
        assert flagged.json()["glossary"]["flagged"] == 1 and flagged.json()["glossary"]["applied"] == 0

        replaced = await env.post("/v1/transliterate-translate", roman_body(ROMAN_FARMING, ROMAN_OTHER, options={"glossary": "replace"}))
        first, second = replaced.json()["results"]
        assert (first["status"], first["text"], first["corrected"], first["transliterated_text"]) == ("ok", "Farming", True, FARMING)
        assert (second["text"], second["corrected"]) == ("business", False)
        assert replaced.json()["glossary"]["applied"] == 1

        off = await env.post("/v1/transliterate-translate", roman_body(ROMAN_FARMING))
        assert off.json()["results"][0]["text"] == "Business" and off.json()["glossary"] == {"applied": 0, "flagged": 0}


async def test_a_glossary_on_another_target_language_is_refused_and_logged_as_a_bad_request(pg):
    async with await Env.start(pg) as env:
        r = await env.post("/v1/transliterate-translate", roman_body(ROMAN_FARMING, target_language="hi", options={"glossary": "replace"}))
        assert r.status_code == 422 and r.json()["detail"] == "options.glossary applies only when target_language is 'en'"
        assert env.bhashini.calls == 0
        row = await env.row(r.headers["X-Request-ID"])
        assert (row.http_status, row.error_kind, row.items, row.target_language) == (422, "bad_request", 1, "hi")


async def test_the_glossary_of_another_tenant_does_not_act(pg):
    bhashini = FakeBhashini()
    bhashini.hooks.append(roman_hook({ROMAN_FARMING: FARMING}, {FARMING: "Business"}))
    async with await Env.start(pg, bhashini=bhashini) as env:
        await env.create_entry("farming", FARMING, wrong=["business"], ready=True)
        other = await env.post("/v1/transliterate-translate", roman_body(ROMAN_FARMING, options={"glossary": "replace"}),
                               service="other", tenant="katha")
        assert other.status_code == 200 and other.json()["results"][0]["text"] == "Business"
        assert other.json()["glossary"]["applied"] == 0


async def test_a_provider_that_is_not_enabled_and_wrong_models_are_refused_through_the_whole_service(pg):
    async with await Env.start(pg) as env:
        google = await env.post("/v1/transliterate-translate", {**roman_body(ROMAN_FARMING), "provider": "google"})
        assert google.status_code == 422 and google.json()["detail"] == "provider 'google' is not enabled"
        wrong_model = await env.post("/v1/transliterate-translate", {**roman_body(ROMAN_FARMING), "transliteration_model": "made/up"})
        assert wrong_model.status_code == 422
        swapped = await env.post("/v1/transliterate-translate", {
            **roman_body(ROMAN_FARMING), "model": TRANSLITERATE_MODEL, "transliteration_model": TRANSLATE_MODEL})
        assert swapped.status_code == 422
        assert env.bhashini.calls == 0


async def test_the_defaults_of_both_tasks_serve_the_endpoint_and_the_listing_says_so(pg):
    bhashini = FakeBhashini()
    bhashini.hooks.append(roman_hook({}, {}))
    async with await Env.start(
            pg, bhashini=bhashini, DEFAULT_TRANSLATION_PROVIDER="bhashini", DEFAULT_TRANSLATION_MODEL=TRANSLATE_MODEL,
            DEFAULT_TRANSLITERATION_PROVIDER="bhashini", DEFAULT_TRANSLITERATION_MODEL=TRANSLITERATE_MODEL) as env:
        listing = (await env.get("/v1/providers")).json()
        assert listing["providers"][0]["transliterate_translate"] is True
        r = await env.post("/v1/transliterate-translate", {"source_language": "kn", "items": [{"id": "a", "text": ROMAN_FARMING}]})
        assert r.status_code == 200
        assert (r.json()["model"], r.json()["transliteration_model"]) == (TRANSLATE_MODEL, TRANSLITERATE_MODEL)
        row = await env.row(r.json()["request_id"])
        assert (row.provider, row.model) == ("bhashini", TRANSLATE_MODEL)


async def test_an_outage_of_the_provider_is_a_502_or_503_with_the_right_log_row(pg):
    bhashini = FakeBhashini()
    async with await Env.start(pg, bhashini=bhashini) as env:
        bhashini.hooks.append(lambda p: status_answer(503))
        outage = await env.post("/v1/transliterate-translate", roman_body(ROMAN_FARMING))
        bhashini.hooks[:] = [lambda p: status_answer(429)]
        quota = await env.post("/v1/transliterate-translate", roman_body(ROMAN_FARMING))
        bhashini.hooks[:] = [lambda p: status_answer(401)]
        auth = await env.post("/v1/transliterate-translate", roman_body(ROMAN_FARMING))
        for response, status, kind in ((outage, 502, "service"), (quota, 503, "quota"), (auth, 502, "auth")):
            assert response.status_code == status
            row = await env.row(response.headers["X-Request-ID"])
            assert (row.http_status, row.error_kind, row.failed_items) == (status, kind, 1)
            assert row.endpoint == "POST /v1/transliterate-translate"


async def test_a_text_the_provider_rejects_fails_alone_through_the_whole_service(pg):
    bhashini = FakeBhashini()
    bhashini.hooks.append(lambda p: status_answer(400) if "BAD" in texts_of(p) and len(texts_of(p)) > 1 else (
        status_answer(422) if texts_of(p) == ["BAD"] else None))
    bhashini.hooks.append(roman_hook({}, {}))
    async with await Env.start(pg, bhashini=bhashini) as env:
        r = await env.post("/v1/transliterate-translate", roman_body(ROMAN_FARMING, "BAD"))
        assert r.status_code == 200
        assert [x["status"] for x in r.json()["results"]] == ["ok", "failed"]
        assert r.json()["results"][1]["error"] == {"kind": "bad_request", "message": "HTTP 422"}
        assert (await env.row(r.json()["request_id"])).failed_items == 1


# ============================================================================================================================ detection
async def test_a_detection_through_the_whole_service_is_logged_without_the_text(pg):
    bhashini = FakeBhashini()
    bhashini.hooks.append(detect_hook({FARMING: [{"langCode": "kn", "langScore": 0.97, "scriptCode": "Knda"}],
                                       ROMAN_OTHER: [{"langCode": "KN", "langScore": 0.4}, {"langCode": "en", "langScore": 0.45}]}))
    async with await Env.start(pg, bhashini=bhashini) as env:
        r = await env.post("/v1/detect-language", detect_body(FARMING, ROMAN_OTHER, top_k=2, trace={"caller_trace_id": "caller-4"}))
        assert r.status_code == 200, r.text
        assert r.json()["results"] == [
            {"id": "i0", "status": "ok", "predictions": [{"language": "kn", "script": "Knda", "confidence": 0.97}]},
            {"id": "i1", "status": "ok", "predictions": [{"language": "en", "script": "Latn", "confidence": 0.45},
                                                         {"language": "kn", "script": "Latn", "confidence": 0.4}]}]
        assert r.json()["usage"] == {"items": 2, "chars": len(FARMING) + len(ROMAN_OTHER), "failed": 0}
        assert env.bhashini.requests[0]["pipelineTasks"] == [{"taskType": "txt-lang-detection", "config": {"serviceId": DETECTION_MODEL}}]
        row = await env.row(r.json()["request_id"])
        assert (row.endpoint, row.tenant_id, row.http_status, row.error_kind, row.caller_trace_id) == (
            "POST /v1/detect-language", "mitra", 200, None, "caller-4")
        assert (row.provider, row.model, row.source_language, row.target_language) == ("bhashini", DETECTION_MODEL, None, None)
        assert (row.items, row.chars, row.failed_items) == (2, len(FARMING) + len(ROMAN_OTHER), 0)


async def test_every_detection_model_of_the_default_list_can_be_chosen_and_the_scale_follows_the_model(pg):
    bhashini = FakeBhashini()
    bhashini.hooks.append(detect_hook({FARMING: [{"langCode": "kn", "langScore": 100.0}]}))
    async with await Env.start(pg, bhashini=bhashini) as env:
        tld = await env.post("/v1/detect-language", detect_body(FARMING, model=TLD_MODEL))
        assert tld.json()["results"][0]["predictions"][0]["confidence"] == 1.0            # 100.0 is a percentage for this model
        other = await env.post("/v1/detect-language", detect_body(FARMING, model=IIIT_DETECTION_MODEL))
        assert other.status_code == 200
        assert other.json()["results"][0] == {                                            # 100.0 is not a score on 0..1: no usable guess
            "id": "i0", "status": "failed", "error": {"kind": "service", "message": "provider returned no language for this text"}}
        assert other.json()["usage"]["failed"] == 1


async def test_the_detection_default_serves_a_request_without_a_provider(pg):
    bhashini = FakeBhashini()
    bhashini.hooks.append(detect_hook({FARMING: [{"langCode": "kn", "langScore": 0.9}]}))
    async with await Env.start(pg, bhashini=bhashini, DEFAULT_DETECTION_PROVIDER="bhashini",
                               DEFAULT_DETECTION_MODEL=DETECTION_MODEL) as env:
        listing = (await env.get("/v1/providers")).json()
        assert listing["defaults"]["detection"] == {"provider": "bhashini", "model": DETECTION_MODEL}
        r = await env.post("/v1/detect-language", {"items": [{"id": "a", "text": FARMING}]})
        assert r.status_code == 200 and r.json()["model"] == DETECTION_MODEL
        assert (await env.row(r.json()["request_id"])).model == DETECTION_MODEL


async def test_without_a_default_or_with_a_wrong_model_the_request_is_a_logged_422(pg):
    async with await Env.start(pg) as env:
        none = await env.post("/v1/detect-language", {"items": [{"id": "a", "text": FARMING}]})
        wrong = await env.post("/v1/detect-language", detect_body(FARMING, model=TRANSLATE_MODEL))
        for response in (none, wrong):
            assert response.status_code == 422
            row = await env.row(response.headers["X-Request-ID"])
            assert (row.http_status, row.error_kind, row.endpoint) == (422, "bad_request", "POST /v1/detect-language")
        assert none.json()["detail"] == "provider and model are required (no default is configured for detection)"
        assert env.bhashini.calls == 0


async def test_a_detection_outage_is_a_502_or_503_with_the_right_log_row(pg):
    bhashini = FakeBhashini()
    async with await Env.start(pg, bhashini=bhashini) as env:
        bhashini.hooks.append(lambda p: status_answer(500))
        outage = await env.post("/v1/detect-language", detect_body(FARMING))
        bhashini.hooks[:] = [lambda p: status_answer(429)]
        quota = await env.post("/v1/detect-language", detect_body(FARMING))
        for response, status, kind in ((outage, 502, "service"), (quota, 503, "quota")):
            assert response.status_code == status
            row = await env.row(response.headers["X-Request-ID"])
            assert (row.http_status, row.error_kind, row.failed_items) == (status, kind, 1)


async def test_the_requests_of_two_tenants_are_logged_apart_for_both_operations(pg):
    bhashini = FakeBhashini()
    bhashini.hooks.append(detect_hook({FARMING: [{"langCode": "kn", "langScore": 0.9}]}))
    bhashini.hooks.append(roman_hook({}, {}))
    async with await Env.start(pg, bhashini=bhashini) as env:
        mine = await env.post("/v1/detect-language", detect_body(FARMING))
        theirs = await env.post("/v1/transliterate-translate", roman_body(ROMAN_FARMING), service="other", tenant="katha")
        assert (await env.row(mine.json()["request_id"])).tenant_id == "mitra"
        assert (await env.row(theirs.json()["request_id"])).tenant_id == "katha"
        missing = await env.get(f"/v1/requests/{theirs.json()['request_id']}", check=False)
        assert missing.status_code == 404                                                  # not visible to the other tenant
        assert (await env.get(f"/v1/requests/{mine.json()['request_id']}")).status_code == 200
