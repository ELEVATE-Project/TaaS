"""
Black-box journeys through the whole service: onboarding of a calling service, translate and transliterate with their defaults and errors,
every limit, and the ways a provider can fail. Real auth and request log on Postgres, the real Bhashini adapter on a fake transport.
Every answer is also checked against docs/openapi.json (see tests/helpers_e2e.py).
"""
from __future__ import annotations

import asyncio

import httpx

from tests.conftest import requires_pg
from tests.helpers_e2e import (
    FARMING,
    HINDI_HELLO,
    NMT_MODEL,
    TRANSLATE_MODEL,
    TRANSLITERATE_MODEL,
    Env,
    FakeBhashini,
    FakeClock,
    service_id_of,
    sleep_then,
    status_answer,
    texts_of,
)

pytestmark = requires_pg


# ============================================================================================================== onboarding
async def test_onboarding_journey_create_grant_rotate_revoke_deactivate(pg):
    async with await Env.start(pg, seed=False) as env:
        await env.do(env.admin.create_tenant, "mitra", "Mitra")
        await env.do(env.admin.create_tenant, "dots", "DOTS")
        service_id, token = await env.do(env.admin.create_service, "analytics", ["mitra"])
        assert token.startswith("svc_") and len(token) == 4 + 43

        async def ping(tok: str, tenant: str = "mitra"):
            return await env.get("/v1/providers", service=None, token=tok, tenant=tenant)

        assert (await ping(token)).status_code == 200
        # a tenant that was not granted yet
        refused = await ping(token, "dots")
        assert refused.status_code == 403 and refused.json()["detail"] == "Service is not authorised to act on behalf of tenant 'dots'."
        # grant: the same token now works for the second tenant, at once
        await env.do(env.admin.grant, "analytics", "dots")
        assert (await ping(token, "dots")).status_code == 200
        # revoke: it stops again, the first tenant is untouched
        await env.do(env.admin.revoke, "analytics", "dots")
        assert (await ping(token, "dots")).status_code == 403
        assert (await ping(token)).status_code == 200
        # rotate: the old token dies with the commit, the new one works
        new_token = await env.do(env.admin.rotate_token, "analytics")
        assert new_token != token
        old = await ping(token)
        assert (old.status_code, old.json()["detail"]) == (401, "Invalid bearer token.")
        assert (await ping(new_token)).status_code == 200
        # the listing never shows a token or a hash
        services, tenants = await env.do(env.admin.list_all)
        listing = "\n".join(env.admin.format_listing(services, tenants))
        assert "analytics" in listing and new_token not in listing and token not in listing
        # deactivate the tenant: every call for it is a 403 whoever the caller is
        await env.do(env.admin.deactivate_tenant, "mitra")
        assert (await ping(new_token)).status_code == 403
        await env.do(env.admin.create_tenant, "extra", "Extra")
        await env.do(env.admin.grant, "analytics", "extra")
        assert (await ping(new_token, "extra")).status_code == 200
        # deactivate the service: its token is now an ordinary invalid token
        await env.do(env.admin.deactivate_service, "analytics")
        dead = await ping(new_token, "extra")
        assert (dead.status_code, dead.json()["detail"]) == (401, "Invalid bearer token.")
        assert service_id is not None


async def test_the_admin_script_refuses_bad_input_without_changing_anything(pg):
    async with await Env.start(pg) as env:
        script = env.admin
        for call, args in (
            (script.create_tenant, ("mitra", "Again")),               # duplicate
            (script.create_tenant, ("Bad Id", "x")),                   # not a slug
            (script.create_service, ("analytics", ["mitra"])),         # duplicate service name
            (script.create_service, ("third", [])),                    # no tenant
            (script.create_service, ("third", ["nobody"])),            # unknown tenant
            (script.grant, ("analytics", "mitra")),                    # already granted
            (script.revoke, ("analytics", "katha")),                   # never granted
            (script.rotate_token, ("nobody",)),
        ):
            try:
                await env.do(call, *args)
            except script.ScriptError:
                continue
            raise AssertionError(f"{call.__name__}{args} was accepted")
        # the existing token still works after all the refusals
        assert (await env.get("/v1/providers")).status_code == 200


async def test_every_protected_route_refuses_without_credentials_and_with_the_wrong_ones(pg):
    async with await Env.start(pg, ENABLE_COMPARE=True) as env:
        routes = [
            ("POST", "/v1/translate", {"source_language": "kn", "items": [{"id": "a", "text": "x"}]}),
            ("POST", "/v1/transliterate", {"source_language": "kn", "items": [{"id": "a", "text": "x"}]}),
            ("POST", "/v1/transliterate-translate", {"source_language": "kn", "items": [{"id": "a", "text": "x"}]}),
            ("POST", "/v1/detect-language", {"items": [{"id": "a", "text": "x"}]}),
            ("POST", "/v1/compare", {"task": "translate", "source_language": "kn", "items": [{"id": "a", "text": "x"}], "targets": []}),
            ("GET", "/v1/providers", None),
            ("GET", "/v1/requests/req_x", None),
            ("GET", "/v1/glossary/entries", None),
            ("POST", "/v1/glossary/entries", {"english_term": "a", "language": "kn", "native_term": "b"}),
            ("GET", "/v1/glossary/export", None),
            ("POST", "/v1/glossary/export/confirm", {"export_id": "00000000-0000-0000-0000-000000000000"}),
        ]
        for method, path, body in routes:
            none = await env.call(method, path, service=None, tenant=None, json=body)
            wrong = await env.call(method, path, service=None, token="svc_" + "z" * 43, json=body)
            no_tenant = await env.call(method, path, tenant=None, json=body)
            not_granted = await env.call(method, path, tenant="katha", json=body)
            assert none.status_code == 401, (path, none.text)
            assert wrong.status_code == 401 and wrong.json()["detail"] == "Invalid bearer token.", path
            assert no_tenant.status_code == 400, (path, no_tenant.text)
            assert not_granted.status_code == 403, (path, not_granted.text)
        # the open routes need nothing
        assert (await env.get("/health", service=None, tenant=None)).status_code == 200
        assert (await env.get("/ready", service=None, tenant=None)).status_code == 200


async def test_authorization_header_edge_cases(pg):
    async with await Env.start(pg) as env:
        token = env.tokens["analytics"]
        good = {"X-Tenant-Id": "mitra"}

        async def get(authorization: str | None, headers: dict | None = None):
            sent = dict(good if headers is None else headers)
            if authorization is not None:
                sent["Authorization"] = authorization
            return await env.get("/v1/providers", service=None, tenant=None, headers=sent)

        assert (await get(f"bearer {token}")).status_code == 200                      # the scheme is case-insensitive
        assert (await get(f"BEARER {token}")).status_code == 200
        assert (await get(f"Bearer  {token}")).status_code == 401                     # two spaces
        assert (await get(f"Bearer {token} ")).status_code == 401                     # trailing space
        assert (await get(f"Basic {token}")).status_code == 401
        assert (await get(f"Bearer {token[4:]}")).status_code == 401                  # the token without its prefix
        assert (await get(token)).status_code == 401
        assert (await get("Bearer ")).status_code == 401
        # the order of the checks: a bad token is reported before a missing tenant, a missing tenant before an ungranted one
        both_wrong = await get("Bearer svc_" + "q" * 43, headers={})
        assert both_wrong.status_code == 401
        assert (await get(f"Bearer {token}", headers={})).status_code == 400
        assert (await get(f"Bearer {token}", headers={"X-Tenant-Id": "   "})).status_code == 400
        # the tenant id is matched exactly after trimming (case matters), an unknown tenant looks like an ungranted one
        padded = await get(f"Bearer {token}", headers={"X-Tenant-Id": "  mitra "})
        assert padded.status_code == 200
        assert (await get(f"Bearer {token}", headers={"X-Tenant-Id": "MITRA"})).status_code == 403
        unknown = await get(f"Bearer {token}", headers={"X-Tenant-Id": "nowhere"})
        ungranted = await get(f"Bearer {token}", headers={"X-Tenant-Id": "katha"})
        assert unknown.status_code == ungranted.status_code == 403


# ===================================================================================================== translate: happy paths
async def test_translate_journey_results_order_usage_and_provider_call(pg):
    bhashini = FakeBhashini({FARMING: "Farming", HINDI_HELLO: "Hello"})
    async with await Env.start(pg, bhashini=bhashini) as env:
        r = await env.translate(FARMING, "second", HINDI_HELLO)
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["provider"] == "bhashini" and body["model"] == TRANSLATE_MODEL
        assert (body["source_language"], body["target_language"]) == ("kn", "en")
        assert [(x["id"], x["status"], x["text"]) for x in body["results"]] == [
            ("i0", "ok", "Farming"), ("i1", "ok", "EN:second"), ("i2", "ok", "Hello")]
        assert all(x["corrected"] is False and x["glossary"] == [] for x in body["results"])
        assert body["usage"] == {"items": 3, "chars": len(FARMING) + len("second") + len(HINDI_HELLO), "failed": 0}
        assert body["glossary"] == {"applied": 0, "flagged": 0}      # a null version is left out
        assert r.headers["X-Request-ID"] == body["request_id"]
        # what Bhashini saw: the model as serviceId, the languages, the token as the plain Authorization header
        assert bhashini.calls == 1
        config = bhashini.requests[0]["pipelineTasks"][0]
        assert config["taskType"] == "translation"
        assert config["config"] == {"language": {"sourceLanguage": "kn", "targetLanguage": "en"}, "serviceId": TRANSLATE_MODEL}
        assert bhashini.auth_headers == ["synthetic-token"]


async def test_results_keep_the_input_order_when_chunks_finish_in_another_order(pg):
    bhashini = FakeBhashini()
    bhashini.hooks.append(lambda p: sleep_then(0.15, httpx.Response(200, content=_ok(p))) if texts_of(p) == ["slow"] else None)
    async with await Env.start(pg, bhashini=bhashini, BHASHINI_MAX_BATCH_SIZE=1) as env:
        r = await env.translate("slow", "fast-1", "fast-2")
        assert [x["id"] for x in r.json()["results"]] == ["i0", "i1", "i2"]
        assert [x["text"] for x in r.json()["results"]] == ["EN:slow", "EN:fast-1", "EN:fast-2"]
        assert bhashini.calls == 3


def _ok(payload):
    from tests.helpers_core import ok_body
    return ok_body([f"EN:{t}" for t in texts_of(payload)])


async def test_a_large_request_is_sent_in_batches(pg):
    bhashini = FakeBhashini()
    async with await Env.start(pg, bhashini=bhashini, BHASHINI_MAX_BATCH_SIZE=4) as env:
        texts = [f"t{n}" for n in range(10)]
        r = await env.translate(*texts)
        assert r.status_code == 200
        assert [x["text"] for x in r.json()["results"]] == [f"EN:{t}" for t in texts]
        assert sorted(len(texts_of(p)) for p in bhashini.requests) == [2, 4, 4]


async def test_transliterate_journey(pg):
    bhashini = FakeBhashini({"namaskara": "ನಮಸ್ಕಾರ"})
    async with await Env.start(pg, bhashini=bhashini) as env:
        r = await env.post("/v1/transliterate", {
            "provider": "bhashini", "model": TRANSLITERATE_MODEL, "source_language": "en", "target_language": "kn",
            "items": [{"id": "a", "text": "namaskara"}]})
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["results"] == [{"id": "a", "status": "ok", "text": "ನಮಸ್ಕಾರ", "corrected": False, "glossary": []}]
        assert (body["source_language"], body["target_language"]) == ("en", "kn")
        assert bhashini.requests[0]["pipelineTasks"][0]["taskType"] == "transliteration"
        row = await env.row(body["request_id"])
        assert row.endpoint == "POST /v1/transliterate" and row.target_language == "kn"
        # the glossary does not exist for transliteration: the option is refused, not ignored
        refused = await env.post("/v1/transliterate", {
            "provider": "bhashini", "model": TRANSLITERATE_MODEL, "source_language": "en", "target_language": "kn",
            "items": [{"id": "a", "text": "x"}], "options": {"glossary": "flag"}})
        assert refused.status_code == 422


async def test_target_language_defaults_to_english_and_other_targets_work(pg):
    async with await Env.start(pg) as env:
        default = await env.translate("x")
        assert default.json()["target_language"] == "en"
        hindi = await env.translate("x", extra_body={"target_language": "hi"})
        assert hindi.status_code == 200 and hindi.json()["target_language"] == "hi"
        assert env.bhashini.requests[-1]["pipelineTasks"][0]["config"]["language"] == {"sourceLanguage": "kn", "targetLanguage": "hi"}


# =============================================================================================== provider and model selection
async def test_defaults_come_from_the_settings_and_the_request_can_override_them(pg):
    async with await Env.start(
            pg, DEFAULT_TRANSLATION_PROVIDER="bhashini", DEFAULT_TRANSLATION_MODEL=NMT_MODEL,
            DEFAULT_TRANSLITERATION_PROVIDER="bhashini", DEFAULT_TRANSLITERATION_MODEL=TRANSLITERATE_MODEL) as env:
        listing = (await env.get("/v1/providers")).json()
        assert listing["defaults"] == {"translation": {"provider": "bhashini", "model": NMT_MODEL},
                                       "transliteration": {"provider": "bhashini", "model": TRANSLITERATE_MODEL},
                                       "detection": None}
        no_choice = await env.translate("x", provider=None)
        assert (no_choice.json()["provider"], no_choice.json()["model"]) == ("bhashini", NMT_MODEL)
        assert service_id_of(env.bhashini.requests[-1]) == NMT_MODEL
        override = await env.translate("x")
        assert override.json()["model"] == TRANSLATE_MODEL and service_id_of(env.bhashini.requests[-1]) == TRANSLATE_MODEL
        translit = await env.post("/v1/transliterate", {
            "source_language": "en", "target_language": "kn", "items": [{"id": "a", "text": "x"}]})
        assert translit.status_code == 200 and translit.json()["model"] == TRANSLITERATE_MODEL
        # the log names the model that was really used
        row = await env.row(no_choice.json()["request_id"])
        assert (row.provider, row.model) == ("bhashini", NMT_MODEL)


async def test_without_defaults_the_request_must_choose_and_half_a_choice_is_refused(pg):
    async with await Env.start(pg) as env:
        listing = (await env.get("/v1/providers")).json()
        assert listing["defaults"] == {"translation": None, "transliteration": None, "detection": None}
        none = await env.translate("x", provider=None)
        assert none.status_code == 422 and "provider and model are required" in none.json()["detail"]
        one_item = [{"id": "a", "text": "x"}]
        only_provider = await env.post("/v1/translate", {"provider": "bhashini", "source_language": "kn", "items": one_item})
        only_model = await env.post("/v1/translate", {"model": TRANSLATE_MODEL, "source_language": "kn", "items": one_item})
        assert only_provider.status_code == only_model.status_code == 422
        assert env.bhashini.calls == 0
        # the refusal is recorded with its kind
        row = await env.row(none.headers["X-Request-ID"])
        assert (row.http_status, row.error_kind, row.tenant_id) == (422, "bad_request", "mitra")


async def test_providers_endpoint_describes_the_deployment(pg):
    async with await Env.start(pg, MAX_ITEMS_PER_REQUEST=17, MAX_TEXT_CHARS=123, ENABLE_COMPARE=True) as env:
        body = (await env.get("/v1/providers")).json()
        assert [p["name"] for p in body["providers"]] == ["bhashini"]
        tasks = body["providers"][0]["tasks"]
        assert [m["model"] for m in tasks["translation"]] == [
            "bhashini/bodhan/Indic-trans-v4", "ai4bharat/indictrans-v2-all-gpu--t4", "bhashini/iiith/nmt-all"]
        assert [m["model"] for m in tasks["transliteration"]] == [TRANSLITERATE_MODEL]
        codes = tasks["translation"][0]["languages"]
        assert "kn" in codes and codes == sorted(codes)
        assert body["limits"] == {"max_items_per_request": 17, "max_text_chars": 123,
                                  "max_request_bytes": env.settings.MAX_REQUEST_BYTES, "enable_compare": True}


async def test_the_model_allow_list_comes_from_the_settings(pg):
    async with await Env.start(pg, BHASHINI_TRANSLATION_MODELS=NMT_MODEL) as env:
        refused = await env.translate("x", model=TRANSLATE_MODEL)
        assert refused.status_code == 422
        assert f"model '{TRANSLATE_MODEL}' is not allowed for translation on bhashini" in refused.json()["detail"]
        assert (await env.translate("x", model=NMT_MODEL)).status_code == 200
        assert env.bhashini.calls == 1


async def test_provider_model_and_language_errors_are_422_and_nothing_reaches_the_provider(pg):
    async with await Env.start(pg, ALLOWED_PROVIDERS="bhashini") as env:
        cases = {
            "unknown provider": dict(provider="nowhere"),
            "google is not enabled": dict(provider="google", model="general/nmt"),
            "unknown model": dict(model="made/up"),
            "a transliteration model for translate": dict(model=TRANSLITERATE_MODEL),
            "unsupported source": dict(source="pa"),                      # not in the IndicTrans table
            "unsupported source, tulu": dict(source="tu"),
            "same source and target": dict(source="hi", extra_body={"target_language": "hi"}),
            "malformed code": dict(source="kannada!"),
            "target not supported": dict(source="kn", extra_body={"target_language": "xx"}),
        }
        for label, kwargs in cases.items():
            response = await env.translate("x", **kwargs)
            assert response.status_code == 422, (label, response.text)
            assert response.headers["X-Request-ID"].startswith("req_")
        assert env.bhashini.calls == 0
        # the same pair works on a model that knows it
        ok = await env.translate("x", source="pa", model=NMT_MODEL)
        assert ok.status_code == 200
        # the transliteration model refuses an unsupported pair as well
        bad = await env.post("/v1/transliterate", {"provider": "bhashini", "model": TRANSLITERATE_MODEL, "source_language": "en",
                                                   "target_language": "xx", "items": [{"id": "a", "text": "x"}]})
        assert bad.status_code == 422


async def test_request_body_validation_answers_422_for_every_malformed_shape(pg):
    async with await Env.start(pg) as env:
        good = {"provider": "bhashini", "model": TRANSLATE_MODEL, "source_language": "kn"}
        bad_bodies = {
            "no items": {**good, "items": []},
            "missing items": good,
            "missing source": {"provider": "bhashini", "model": TRANSLATE_MODEL, "items": [{"id": "a", "text": "x"}]},
            "blank text": {**good, "items": [{"id": "a", "text": "   "}]},
            "control character": {**good, "items": [{"id": "a", "text": "a\x00b"}]},
            "empty id": {**good, "items": [{"id": "", "text": "x"}]},
            "padded id": {**good, "items": [{"id": " a", "text": "x"}]},
            "duplicate ids": {**good, "items": [{"id": "a", "text": "x"}, {"id": "a", "text": "y"}]},
            "unknown field": {**good, "items": [{"id": "a", "text": "x"}], "surprise": 1},
            "unknown item field": {**good, "items": [{"id": "a", "text": "x", "lang": "kn"}]},
            "bad glossary mode": {**good, "items": [{"id": "a", "text": "x"}], "options": {"glossary": "always"}},
            "text is a number": {**good, "items": [{"id": "a", "text": 5}]},
            "non ascii trace id": {**good, "items": [{"id": "a", "text": "x"}], "trace": {"caller_trace_id": "ವ್ಯ"}},
            "blank trace id": {**good, "items": [{"id": "a", "text": "x"}], "trace": {"caller_trace_id": "  "}},
        }
        for label, body in bad_bodies.items():
            response = await env.post("/v1/translate", body)
            assert response.status_code == 422, (label, response.status_code, response.text)
        not_json = await env.call("POST", "/v1/translate", content=b"{not json", headers={"Content-Type": "application/json"})
        assert not_json.status_code == 422
        assert env.bhashini.calls == 0


# ================================================================================================================== limits
async def test_item_count_and_text_length_limits(pg):
    async with await Env.start(pg, MAX_ITEMS_PER_REQUEST=3, MAX_TEXT_CHARS=10) as env:
        too_many = await env.translate("a", "b", "c", "d")
        assert too_many.status_code == 422 and "too many items: 4 (the maximum is 3)" in too_many.json()["detail"]
        assert env.bhashini.calls == 0
        # exactly at the limits works; one text over the length limit fails alone, without a provider call for it
        r = await env.translate("a" * 10, "b" * 11, "c")
        assert r.status_code == 200
        results = r.json()["results"]
        assert [x["status"] for x in results] == ["ok", "failed", "ok"]
        assert results[1]["error"] == {"kind": "bad_request", "message": "text is longer than 10 characters"} and "text" not in results[1]
        assert r.json()["usage"] == {"items": 3, "chars": 10 + 11 + 1, "failed": 1}
        assert "b" * 11 not in env.bhashini.all_texts()
        # every text too long: still a 200 and no provider call at all
        calls = env.bhashini.calls
        allbad = await env.translate("x" * 11, "y" * 11)
        assert allbad.status_code == 200 and [x["status"] for x in allbad.json()["results"]] == ["failed", "failed"]
        assert env.bhashini.calls == calls
        row = await env.row(allbad.json()["request_id"])
        assert (row.http_status, row.failed_items, row.items) == (200, 2, 2)


async def test_the_character_limit_counts_characters_not_bytes(pg):
    async with await Env.start(pg, MAX_TEXT_CHARS=6) as env:
        six_kannada = FARMING[:6]                 # six code points, many bytes
        r = await env.translate(six_kannada)
        assert r.json()["results"][0]["status"] == "ok"


async def test_body_size_limit_413_by_header_by_stream_and_by_a_lying_header(pg):
    async with await Env.start(pg, MAX_REQUEST_BYTES=3000) as env:
        big = {"provider": "bhashini", "model": TRANSLATE_MODEL, "source_language": "kn", "items": [{"id": "a", "text": "x" * 4000}]}
        by_header = await env.post("/v1/translate", big)
        assert by_header.status_code == 413 and by_header.json() == {"detail": "Request body too large."}
        assert by_header.headers["X-Request-ID"].startswith("req_")

        import json as jsonlib
        payload = jsonlib.dumps(big).encode()

        async def chunks():
            for start in range(0, len(payload), 500):
                yield payload[start:start + 500]

        streamed = await env.call("POST", "/v1/translate", content=chunks(), headers={"Content-Type": "application/json"})
        assert streamed.status_code == 413, streamed.text
        lying = await env.call("POST", "/v1/translate", content=payload,
                               headers={"Content-Type": "application/json", "Content-Length": "100"})
        assert lying.status_code == 413 and lying.json() == {"detail": "Request body too large."}
        assert env.bhashini.calls == 0
        # under the limit it works, and the limit applies to every route (the unauthenticated ones too)
        assert (await env.translate("x" * 100)).status_code == 200
        glossary = await env.post("/v1/glossary/entries", {"english_term": "a", "language": "kn", "native_term": "b", "note": "n" * 4000})
        assert glossary.status_code == 413
        health = await env.call("POST", "/health", service=None, tenant=None, content=b"x" * 4000)
        assert health.status_code == 413
        # a rejected body is not attributable to a tenant: it gets no request_log row (only the one 200 translate has one)
        assert [row.http_status for row in await env.request_rows()] == [200]


async def test_rate_limit_429_with_a_fake_clock(pg):
    async with await Env.start(pg, RATE_LIMIT_PER_MINUTE=3) as env:
        clock = FakeClock()
        env.set_rate_clock(clock)
        for _ in range(3):
            assert (await env.get("/v1/providers")).status_code == 200
        blocked = await env.get("/v1/providers")
        assert blocked.status_code == 429 and blocked.json() == {"detail": "Rate limit exceeded."}
        assert blocked.headers["Retry-After"] == "60" and blocked.headers["X-Request-ID"].startswith("req_")
        assert (await env.translate("x")).status_code == 429                              # every authenticated route shares the window
        clock.advance(20)
        assert (await env.get("/v1/providers")).headers["Retry-After"] == "40"
        # another calling service has its own window; health is never counted
        assert (await env.get("/v1/providers", service="other", tenant="katha")).status_code == 200
        for _ in range(5):
            assert (await env.get("/health", service=None, tenant=None)).status_code == 200
        # credentials that are refused are not counted against the real caller, however many there are
        for number in range(8):
            assert (await env.get("/v1/providers", service=None, token=f"svc_{number:043d}")).status_code == 401
            assert (await env.get("/v1/providers", tenant="nowhere")).status_code == 403
        # the window ends: the first caller may call again, with a fresh count
        clock.advance(41)
        for _ in range(3):
            assert (await env.get("/v1/providers")).status_code == 200
        assert (await env.get("/v1/providers")).status_code == 429


async def test_requests_that_are_not_service_tokens_share_one_coarse_window(pg):
    async with await Env.start(pg, RATE_LIMIT_PER_MINUTE=1) as env:       # the coarse window allows 10 times the setting
        clock = FakeClock()
        env.set_rate_clock(clock)
        for _ in range(10):
            assert (await env.get("/v1/providers", service=None, tenant=None)).status_code == 401
        assert (await env.get("/v1/providers", service=None, token="junk")).status_code == 429       # any other shape shares the window
        limited = await env.get("/v1/providers", service=None, tenant=None)
        assert limited.status_code == 429 and int(limited.headers["Retry-After"]) >= 1
        # a real caller is not affected by that flood, and health is exempt
        assert (await env.get("/v1/providers")).status_code == 200
        assert (await env.get("/health", service=None, tenant=None)).status_code == 200
        clock.advance(61)
        assert (await env.get("/v1/providers", service=None, tenant=None)).status_code == 401


async def test_rate_limit_is_off_by_default(pg):
    async with await Env.start(pg) as env:
        for _ in range(30):
            assert (await env.get("/v1/providers")).status_code == 200


# ================================================================================================================== failures
async def test_partial_failure_one_bad_text_does_not_hide_the_others(pg):
    bhashini = FakeBhashini()
    bhashini.hooks.append(lambda p: status_answer(400) if "BAD" in texts_of(p) else None)
    async with await Env.start(pg, bhashini=bhashini) as env:
        r = await env.translate("good-1", "BAD", "good-2")
        assert r.status_code == 200, r.text
        results = r.json()["results"]
        assert [x["status"] for x in results] == ["ok", "failed", "ok"]
        assert results[1]["error"]["kind"] == "bad_request" and "HTTP 400" in results[1]["error"]["message"]
        assert [x["text"] for x in (results[0], results[2])] == ["EN:good-1", "EN:good-2"]
        assert r.json()["usage"]["failed"] == 1
        # one batch call, then the three texts one by one
        assert bhashini.calls == 4
        row = await env.row(r.json()["request_id"])
        assert (row.http_status, row.failed_items, row.items) == (200, 1, 3)


async def test_failed_items_are_not_sent_to_the_glossary_and_the_good_ones_still_are(pg):
    bhashini = FakeBhashini({FARMING: "Business"})
    bhashini.hooks.append(lambda p: status_answer(400) if "BAD" in texts_of(p) else None)
    async with await Env.start(pg, bhashini=bhashini) as env:
        await env.create_entry("farming", FARMING, wrong=["business"], ready=True)
        r = await env.translate(FARMING, "BAD", glossary="replace")
        results = r.json()["results"]
        assert (results[0]["status"], results[0]["text"], results[0]["corrected"]) == ("ok", "Farming", True)
        assert results[1]["status"] == "failed" and results[1]["glossary"] == []
        assert r.json()["glossary"]["applied"] == 1


async def test_provider_outage_is_502_and_names_no_secret(pg):
    bhashini = FakeBhashini()
    bhashini.hooks.append(lambda p: status_answer(503))
    async with await Env.start(pg, bhashini=bhashini) as env:
        r = await env.translate("secret text", "other")
        assert r.status_code == 502
        assert "bhashini" in r.json()["detail"] and "synthetic-token" not in r.text and "secret text" not in r.text
        row = await env.row(r.headers["X-Request-ID"])
        assert (row.http_status, row.error_kind, row.failed_items, row.items) == (502, "service", 2, 2)


async def test_other_outage_shapes_are_502_too(pg):
    async with await Env.start(pg) as env:
        scenarios = {
            "rejected credentials": lambda p: status_answer(401),
            "forbidden": lambda p: status_answer(403),
            "malformed JSON": lambda p: httpx.Response(200, content=b"<html>not json</html>"),
            "wrong shape": lambda p: httpx.Response(200, content=b'{"pipelineResponse": []}'),
            "too few outputs": lambda p: httpx.Response(200, content=_short_body()),
            "redirect": lambda p: httpx.Response(302, headers={"Location": "https://evil.example/"}),
            "unexpected 3xx": lambda p: status_answer(300),
        }
        for label, hook in scenarios.items():
            env.bhashini.hooks[:] = [hook]
            r = await env.translate("a", "b")
            assert r.status_code == 502, (label, r.status_code, r.text)
            assert "evil.example" not in r.text
        env.bhashini.hooks[:] = [lambda p: (_ for _ in ()).throw(httpx.ConnectError("boom connect"))]
        net = await env.translate("a")
        assert net.status_code == 502 and "boom" not in net.text


def _short_body() -> bytes:
    from tests.helpers_core import ok_body
    return ok_body(["only one"])


async def test_provider_quota_is_503_and_a_failure_kind_is_recorded(pg):
    bhashini = FakeBhashini()
    bhashini.hooks.append(lambda p: status_answer(429))
    async with await Env.start(pg, bhashini=bhashini) as env:
        r = await env.translate("a")
        assert r.status_code == 503, r.text
        row = await env.row(r.headers["X-Request-ID"])
        assert (row.http_status, row.error_kind) == (503, "quota")


async def test_retries_recover_from_a_flaky_provider(pg):
    bhashini = FakeBhashini()
    state = {"n": 0}

    def flaky(payload):
        state["n"] += 1
        return status_answer(500) if state["n"] <= 2 else None

    bhashini.hooks.append(flaky)
    async with await Env.start(pg, bhashini=bhashini, BHASHINI_MAX_RETRIES=2) as env:
        r = await env.translate("a")
        assert r.status_code == 200 and r.json()["results"][0]["text"] == "EN:a"
        assert bhashini.calls == 3


async def test_the_request_deadline_fails_the_unfinished_items_and_keeps_the_finished(pg):
    bhashini = FakeBhashini()
    bhashini.hooks.append(lambda p: sleep_then(5, status_answer(200)) if texts_of(p) == ["slow"] else None)
    async with await Env.start(pg, bhashini=bhashini, BHASHINI_MAX_BATCH_SIZE=1, REQUEST_TIMEOUT_SECONDS=0.5,
                               BHASHINI_TIMEOUT_SECONDS=0.4, GOOGLE_TIMEOUT_SECONDS=0.4) as env:
        started = asyncio.get_running_loop().time()
        r = await env.translate("fast", "slow")
        took = asyncio.get_running_loop().time() - started
        assert r.status_code == 200 and took < 3
        results = r.json()["results"]
        assert (results[0]["status"], results[0]["text"]) == ("ok", "EN:fast")
        assert results[1]["status"] == "failed" and results[1]["error"] == {"kind": "service", "message": "request timeout"}


async def test_the_request_deadline_with_nothing_finished_is_502(pg):
    bhashini = FakeBhashini()
    bhashini.hooks.append(lambda p: sleep_then(5, status_answer(200)))
    async with await Env.start(pg, bhashini=bhashini, REQUEST_TIMEOUT_SECONDS=0.3, BHASHINI_TIMEOUT_SECONDS=0.2,
                               GOOGLE_TIMEOUT_SECONDS=0.2) as env:
        r = await env.translate("a", "b")
        assert r.status_code == 502


async def test_provider_empty_output_is_a_failed_item_not_an_empty_translation(pg):
    async with await Env.start(pg, bhashini=FakeBhashini({"empty": "   "})) as env:
        r = await env.translate("empty", "fine")
        assert [x["status"] for x in r.json()["results"]] == ["failed", "ok"]
        assert r.json()["results"][0]["error"]["kind"] == "service"


async def test_a_deactivated_tenant_cannot_translate_and_nothing_is_sent_to_the_provider(pg):
    async with await Env.start(pg) as env:
        assert (await env.translate("a")).status_code == 200
        await env.do(env.admin.deactivate_tenant, "mitra")
        r = await env.translate("a")
        assert r.status_code == 403
        assert env.bhashini.calls == 1
