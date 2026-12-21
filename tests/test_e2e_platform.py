"""
Black-box tests of what surrounds the translation work: request ids and traces, the request log and its lookup, the compare
endpoint switched on and off, liveness and readiness (also with a failing database), the documentation routes in production, the logs,
and the check of the real answers against docs/openapi.json. Real auth and request log on Postgres; only the provider's HTTP transport
is fake.
"""
from __future__ import annotations

import datetime as dt

import httpx
import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from tests.conftest import requires_pg
from tests.helpers_e2e import (
    FARMING,
    NMT_MODEL,
    TRANSLATE_MODEL,
    TRANSLITERATE_MODEL,
    Env,
    FakeBhashini,
    OpenApiChecker,
    SchemaError,
    parse_log_lines,
    service_id_of,
    status_answer,
    summaries,
    texts_of,
)
from translation_service import __version__
from translation_service.db.models import RequestLog
from translation_service.providers.registry import ProviderRegistry

pytestmark = requires_pg

MARKER = "ZZ-E2E-MARKER-71c4"                     # request text that must never reach a log line
TRACEPARENT = "00-" + "a" * 32 + "-" + "b" * 16 + "-01"


# ======================================================================================================== trace and request log
async def test_request_id_and_trace_ids_reach_the_response_the_logs_and_the_request_log(pg, capsys):
    bhashini = FakeBhashini()
    bhashini.hooks.append(lambda p: status_answer(400) if "BAD" in texts_of(p) else None)     # makes the service log a warning too
    async with await Env.start(pg, bhashini=bhashini) as env:
        r = await env.translate("one", "BAD", headers={"X-Request-ID": "caller-123", "traceparent": TRACEPARENT})
        assert r.status_code == 200
        request_id = r.json()["request_id"]
        assert r.headers["X-Request-ID"] == request_id and request_id.startswith("req_") and request_id != "caller-123"

        row = await env.row(request_id)
        assert (row.caller_trace_id, row.tenant_id, row.endpoint, row.http_status) == ("caller-123", "mitra", "POST /v1/translate", 200)
        looked_up = await env.get(f"/v1/requests/{request_id}")
        assert looked_up.status_code == 200
        entry = looked_up.json()
        assert entry["request_id"] == request_id and entry["caller_trace_id"] == "caller-123"
        assert (entry["provider"], entry["model"], entry["source_language"], entry["target_language"]) == (
            "bhashini", TRANSLATE_MODEL, "kn", "en")
        assert (entry["items"], entry["chars"], entry["failed_items"], entry["error_kind"]) == (2, len("one") + len("BAD"), 1, None)
        assert entry["latency_ms"] >= 0 and dt.datetime.fromisoformat(entry["created_at"].replace("Z", "+00:00")).tzinfo is not None
        assert entry["service_id"] == str(env.service_ids.get("analytics", entry["service_id"]))

    lines = parse_log_lines(capsys.readouterr().out)
    summary = next(line for line in summaries(lines) if line["request_id"] == request_id)
    assert (summary["caller_trace_id"], summary["traceparent"], summary["tenant_id"], summary["http_status"]) == (
        "caller-123", TRACEPARENT, "mitra", 200)
    assert (summary["provider"], summary["model"], summary["items"], summary["failed_items"]) == ("bhashini", TRANSLATE_MODEL, 2, 1)
    # every other line of the request carries the same ids (the warning of the retry one by one)
    inner = [line for line in lines if line.get("request_id") == request_id and line.get("event") == "batch_rejected_retrying_one_by_one"]
    assert len(inner) == 1
    assert (inner[0]["caller_trace_id"], inner[0]["traceparent"], inner[0]["tenant_id"]) == ("caller-123", TRACEPARENT, "mitra")


async def test_the_body_trace_id_wins_over_the_header_and_bad_header_values_are_ignored(pg):
    async with await Env.start(pg) as env:
        both = await env.translate("x", headers={"X-Request-ID": "from-header"}, extra_body={"trace": {"caller_trace_id": "from-body"}})
        assert (await env.row(both.json()["request_id"])).caller_trace_id == "from-body"
        for label, value in (("too long", "x" * 201), ("blank", "   "), ("not ascii", "ವ್ಯ".encode())):
            r = await env.translate("x", headers={"X-Request-ID": value})
            assert r.status_code == 200, label
            assert (await env.row(r.json()["request_id"])).caller_trace_id is None, label
        at_limit = await env.translate("x", headers={"X-Request-ID": "y" * 200})
        assert (await env.row(at_limit.json()["request_id"])).caller_trace_id == "y" * 200
        none = await env.translate("x")
        assert (await env.row(none.json()["request_id"])).caller_trace_id is None
        # the trace of the body is checked like any other input
        bad = await env.translate("x", extra_body={"trace": {"caller_trace_id": "bad\x01id"}})
        assert bad.status_code == 422


async def test_request_log_rows_for_every_kind_of_outcome(pg):
    bhashini = FakeBhashini()
    async with await Env.start(pg, bhashini=bhashini) as env:
        ok = await env.translate("a")
        invalid_body = await env.post("/v1/translate", {"source_language": "kn"})              # pydantic 422
        bad_model = await env.translate("a", model="made/up")
        bhashini.hooks.append(lambda p: status_answer(503))
        outage = await env.translate("a")
        bhashini.hooks[:] = [lambda p: status_answer(429)]
        quota = await env.translate("a")
        for response, status, kind in ((ok, 200, None), (invalid_body, 422, "bad_request"), (bad_model, 422, "bad_request"),
                                       (outage, 502, "service"),
                                       (quota, 503, "quota")):
            row = await env.row(response.headers["X-Request-ID"])
            assert (row.http_status, row.error_kind) == (status, kind)
            assert row.tenant_id == "mitra" and row.endpoint == "POST /v1/translate"
        assert (await env.row(invalid_body.headers["X-Request-ID"])).items == 0       # never parsed: no counts
        # a call that never authenticated is logged but cannot be attributed: no row
        anonymous = await env.post("/v1/translate", {"source_language": "kn"}, service=None, tenant=None)
        assert anonymous.status_code == 401
        assert all(row.request_id != anonymous.headers["X-Request-ID"] for row in await env.request_rows())
        # the lookup itself is logged under the route, not under the concrete id
        await env.get(f"/v1/requests/{ok.headers['X-Request-ID']}")
        endpoints = {row.endpoint for row in await env.request_rows()}
        assert "GET /v1/requests/{request_id}" in endpoints and not any(ok.headers["X-Request-ID"] in e for e in endpoints)


async def test_request_lookup_rules(pg):
    async with await Env.start(pg) as env:
        await env.do(env.admin.grant, "analytics", "katha")
        mine = (await env.translate("a")).json()["request_id"]
        found = await env.get(f"/v1/requests/{mine}")
        assert found.status_code == 200
        # unknown ids, ids of another tenant (also of the same calling service) and odd ids all look the same
        unknown = await env.get("/v1/requests/req_does_not_exist")
        other_tenant = await env.get(f"/v1/requests/{mine}", tenant="katha")
        other_service = await env.get(f"/v1/requests/{mine}", service="other", tenant="katha")
        assert (unknown.status_code, other_tenant.status_code, other_service.status_code) == (404, 404, 404)
        assert unknown.json() == other_tenant.json() == other_service.json() == {"detail": "Request not found."}
        for odd in ("%27%20OR%201%3D1--", "a" * 300, "req_%C3%A9", "%FF"):
            assert (await env.get(f"/v1/requests/{odd}")).status_code == 404
        # the row of a translate for the other tenant is visible to that tenant only
        theirs = (await env.translate("b", tenant="katha")).json()["request_id"]
        assert (await env.get(f"/v1/requests/{theirs}", tenant="katha")).status_code == 200
        assert (await env.get(f"/v1/requests/{theirs}", tenant="mitra")).status_code == 404


async def test_with_the_request_log_switched_off_nothing_is_stored_and_lookups_are_404(pg):
    async with await Env.start(pg, REQUEST_LOG_DB=False) as env:
        r = await env.translate("a")
        assert r.status_code == 200
        assert await env.request_rows() == []
        assert (await env.get(f"/v1/requests/{r.json()['request_id']}")).status_code == 404


async def test_a_broken_request_log_never_fails_the_call(pg, capsys):
    class BrokenLogSessions:
        """The real sessionmaker, except that adding a RequestLog row fails (the middleware's insert)."""

        def __init__(self, real: async_sessionmaker):
            self.real = real

        def __call__(self):
            session = self.real()
            original = session.add

            def add(instance, *args, **kwargs):
                if isinstance(instance, RequestLog):
                    raise RuntimeError("request_log is broken")
                return original(instance, *args, **kwargs)

            session.add = add
            return session

    async with await Env.start(pg, sessionmaker=BrokenLogSessions(pg.sessionmaker)) as env:
        r = await env.translate("a")
        assert r.status_code == 200 and r.json()["results"][0]["text"] == "EN:a"
        assert await env.request_rows() == []
    lines = parse_log_lines(capsys.readouterr().out)
    assert any(line.get("event") == "request_log_write_failed" and line.get("request_id") == r.json()["request_id"] for line in lines)
    assert any(line.get("event") == "request" and line.get("http_status") == 200 for line in lines)


# =================================================================================================================== compare
async def test_compare_is_a_404_for_everybody_while_it_is_off(pg):
    async with await Env.start(pg) as env:
        valid = {"task": "translate", "source_language": "kn", "items": [{"id": "a", "text": "x"}],
                 "targets": [{"provider": "bhashini", "model": TRANSLATE_MODEL}, {"provider": "bhashini", "model": NMT_MODEL}]}
        for label, kwargs in {"valid": dict(json=valid), "bad body": dict(json={"nonsense": True}), "no credentials": dict(
                json=valid, service=None, tenant=None), "wrong token": dict(json=valid, service=None, token="svc_" + "x" * 43)}.items():
            r = await env.call("POST", "/v1/compare", **kwargs)
            assert (r.status_code, r.json()) == (404, {"detail": "Not found."}), label
        unknown = await env.call("POST", "/v1/does-not-exist", json={})
        assert unknown.status_code == 404
        assert (await env.get("/v1/providers")).json()["limits"]["enable_compare"] is False
        assert env.bhashini.calls == 0


async def test_compare_journey_with_two_targets(pg):
    bhashini = FakeBhashini({"ಬೀಜ": "seed"})
    bhashini.hooks.append(
        lambda p: httpx.Response(200, content=_body([f"NMT:{t}" for t in texts_of(p)])) if service_id_of(p) == NMT_MODEL else None)
    async with await Env.start(pg, bhashini=bhashini, ENABLE_COMPARE=True) as env:
        await env.create_entry("farming", FARMING, wrong=["business"], ready=True)       # compare must not apply it
        body = {"task": "translate", "source_language": "kn", "items": [{"id": "a", "text": "ಬೀಜ"}, {"id": "b", "text": FARMING}],
                "targets": [{"provider": "bhashini", "model": NMT_MODEL}, {"provider": "bhashini", "model": TRANSLATE_MODEL}]}
        r = await env.post("/v1/compare", body)
        assert r.status_code == 200, r.text
        data = r.json()
        assert r.headers["X-Request-ID"] == data["request_id"] and data["task"] == "translate"
        assert [item["id"] for item in data["results"]] == ["a", "b"]
        for item, source in zip(data["results"], ("ಬೀಜ", FARMING), strict=True):
            assert [(o["model"], o["status"]) for o in item["outputs"]] == [(NMT_MODEL, "ok"), (TRANSLATE_MODEL, "ok")]   # in target order
            assert item["outputs"][0]["text"] == f"NMT:{source}"
        assert data["results"][0]["outputs"][1]["text"] == "seed"
        assert data["targets"] == [{"provider": "bhashini", "model": NMT_MODEL, "failed": 0, "ok": 2},
                                   {"provider": "bhashini", "model": TRANSLATE_MODEL, "failed": 0, "ok": 2}]
        row = await env.row(data["request_id"])
        assert row.endpoint == "POST /v1/compare" and row.provider == "compare" and row.items == 2 and row.http_status == 200
        assert row.model == f"bhashini/{NMT_MODEL},bhashini/{TRANSLATE_MODEL}"
        # no glossary option exists here
        refused = await env.post("/v1/compare", {**body, "options": {"glossary": "replace"}})
        assert refused.status_code == 422
        # transliteration compares on its own model list
        translit = await env.post("/v1/compare", {"task": "transliterate", "source_language": "en", "target_language": "kn",
                                                  "items": [{"id": "a", "text": "namaskara"}],
                                                  "targets": [{"provider": "bhashini", "model": TRANSLITERATE_MODEL},
                                                              {"provider": "bhashini", "model": TRANSLATE_MODEL}]})
        assert translit.status_code == 422 and "targets[1]" in translit.json()["detail"]


def _body(texts):
    from tests.helpers_core import ok_body
    return ok_body(texts)


async def test_compare_a_failing_target_does_not_fail_the_others_and_all_failing_is_still_a_200(pg):
    bhashini = FakeBhashini()
    bhashini.hooks.append(lambda p: status_answer(500) if service_id_of(p) == NMT_MODEL else None)
    async with await Env.start(pg, bhashini=bhashini, ENABLE_COMPARE=True) as env:
        body = {"task": "translate", "source_language": "kn", "items": [{"id": "a", "text": "x"}, {"id": "b", "text": "y"}],
                "targets": [{"provider": "bhashini", "model": TRANSLATE_MODEL}, {"provider": "bhashini", "model": NMT_MODEL}]}
        r = await env.post("/v1/compare", body)
        assert r.status_code == 200
        outputs = r.json()["results"][0]["outputs"]
        assert outputs[0]["status"] == "ok" and outputs[1]["status"] == "failed" and outputs[1]["error"]["kind"] == "service"
        assert "text" not in outputs[1]
        assert [(t["ok"], t["failed"]) for t in r.json()["targets"]] == [(2, 0), (0, 2)]
        row = await env.row(r.json()["request_id"])
        assert (row.failed_items, row.error_kind) == (2, None)
        # every target down: still a 200 with everything failed, and the log row says why
        bhashini.hooks[:] = [lambda p: status_answer(503)]
        allfail = await env.post("/v1/compare", body)
        assert allfail.status_code == 200
        assert all(o["status"] == "failed" for item in allfail.json()["results"] for o in item["outputs"])
        row = await env.row(allfail.json()["request_id"])
        assert (row.failed_items, row.error_kind, row.http_status) == (4, "service", 200)


async def test_compare_refuses_what_it_cannot_run(pg):
    async with await Env.start(pg, ENABLE_COMPARE=True, COMPARE_MAX_ITEMS=2, COMPARE_MAX_TARGETS=2) as env:
        two = [{"provider": "bhashini", "model": TRANSLATE_MODEL}, {"provider": "bhashini", "model": NMT_MODEL}]
        base = {"task": "translate", "source_language": "kn", "items": [{"id": "a", "text": "x"}], "targets": two}
        cases = {
            "one target": {**base, "targets": two[:1]},
            "no targets": {**base, "targets": []},
            "duplicate targets": {**base, "targets": [two[0], two[0]]},
            "three targets over the limit": {
                **base, "targets": [*two, {"provider": "bhashini", "model": "ai4bharat/indictrans-v2-all-gpu--t4"}]},
            "three items over the limit": {**base, "items": [{"id": str(n), "text": "x"} for n in range(3)]},
            "unknown provider": {**base, "targets": [two[0], {"provider": "nowhere", "model": "m"}]},
            "google not enabled": {**base, "targets": [two[0], {"provider": "google", "model": "general/nmt"}]},
            "model not allowed": {**base, "targets": [two[0], {"provider": "bhashini", "model": "made/up"}]},
            "pair not supported": {**base, "source_language": "pa"},
            "unknown task": {**base, "task": "summarise"},
            "duplicate item ids": {**base, "items": [{"id": "a", "text": "x"}, {"id": "a", "text": "y"}]},
            "malformed language": {**base, "source_language": "k"},
        }
        for label, body in cases.items():
            r = await env.post("/v1/compare", body)
            assert r.status_code == 422, (label, r.status_code, r.text)
        assert env.bhashini.calls == 0
        indexed = await env.post("/v1/compare", cases["model not allowed"])
        assert "targets[1]" in indexed.json()["detail"]


# ============================================================================================================ health and ready
async def test_health_and_ready_in_a_healthy_deployment(pg):
    async with await Env.start(pg) as env:
        health = await env.get("/health", service=None, tenant=None)
        assert health.status_code == 200 and health.json() == {"status": "ok", "version": __version__}
        ready = await env.get("/ready", service=None, tenant=None)
        assert ready.status_code == 200 and ready.json() == {"status": "ready", "checks": {"database": "ok", "providers": ["bhashini"]}}


async def test_ready_is_503_without_a_provider_and_health_stays_ok(pg):
    async with await Env.start(pg, registry=ProviderRegistry({})) as env:
        ready = await env.get("/ready", service=None, tenant=None)
        assert ready.status_code == 503
        assert ready.json() == {"status": "not_ready", "checks": {"database": "ok", "providers": "unavailable"}}
        assert (await env.get("/health", service=None, tenant=None)).status_code == 200


async def test_a_failing_database_is_reported_without_leaking_and_translate_answers_503(pg, capsys):
    secret = "pa55-NOT-A-REAL-SECRET"
    engine = create_async_engine(f"postgresql+asyncpg://svc_user:{secret}@127.0.0.1:1/missingdb")
    broken = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with await Env.start(pg, seed=False, sessionmaker=broken) as env:
            ready = await env.get("/ready", service=None, tenant=None)
            assert ready.status_code == 503
            assert ready.json() == {"status": "not_ready", "checks": {"database": "unavailable", "providers": ["bhashini"]}}
            health = await env.get("/health", service=None, tenant=None)
            assert health.status_code == 200
            # an authenticated route cannot reach the database: a retryable 503 with the request id, nothing about the cause
            failed = await env.translate("x", token="svc_" + "k" * 43, tenant="mitra", service=None)
            assert failed.status_code == 503 and failed.json() == {"detail": "Database unavailable."}
            assert failed.headers["X-Request-ID"].startswith("req_")
            for response in (ready, health, failed):
                assert secret not in response.text and "127.0.0.1" not in response.text and "svc_user" not in response.text
            assert env.bhashini.calls == 0
    finally:
        await engine.dispose()
    out = capsys.readouterr().out
    assert secret not in out and "svc_user" not in out
    lines = parse_log_lines(out)
    failure = next(line for line in summaries(lines) if line["request_id"] == failed.headers["X-Request-ID"])
    assert failure["level"] == "error" and failure["http_status"] == 503 and failure["error_kind"] == "service"
    unavailable = [line for line in lines if line.get("event") == "database_unavailable"]
    assert len(unavailable) == 1 and unavailable[0]["request_id"] == failed.headers["X-Request-ID"]
    assert not [line for line in lines if line.get("event") == "unhandled_exception"]
    assert any(line.get("event") == "readiness_check_failed" and line.get("check") == "database" for line in lines)


# ============================================================================================================ documentation routes
async def test_docs_routes_exist_outside_production(pg):
    async with await Env.start(pg, ENV="dev") as env:
        for path in ("/docs", "/redoc"):
            assert (await env.get(path, service=None, tenant=None, check=False)).status_code == 200
        served = await env.get("/openapi.json", service=None, tenant=None, check=False)
        assert served.status_code == 200 and set(served.json()["paths"]) == set(env.checker.document["paths"])


@pytest.mark.parametrize("path", ["/docs", "/redoc", "/openapi.json", "/docs/oauth2-redirect"])
async def test_docs_routes_are_absent_in_production(pg, path):
    async with await Env.start(pg, ENV="prod") as env:
        response = await env.get(path, service=None, tenant=None, check=False)
        assert response.status_code == 404
        # the API itself still works
        assert (await env.translate("x")).status_code == 200


# ================================================================================================================ the logs
async def test_every_request_makes_one_summary_line_and_no_text_or_secret_is_logged(pg, capsys):
    bhashini = FakeBhashini()
    async with await Env.start(pg, bhashini=bhashini, ENABLE_COMPARE=True) as env:
        token = env.tokens["analytics"]
        await env.create_entry(MARKER, "ಗುರುತು", wrong=[MARKER + "x"], note=MARKER, ready=True)
        await env.translate(MARKER, MARKER + " two", glossary="flag", headers={"traceparent": TRACEPARENT})
        await env.translate(MARKER, token="svc_" + "y" * 43, service=None)                              # 401
        await env.translate(MARKER, model="made/up")                                                   # 422
        await env.post("/v1/translate", {"source_language": "kn", "items": [{"id": "a", "text": MARKER}], "bogus": MARKER})   # body 422
        await env.post("/v1/transliterate", {"provider": "bhashini", "model": TRANSLITERATE_MODEL, "source_language": "en",
                                             "target_language": "kn", "items": [{"id": "t", "text": MARKER}]})
        await env.post("/v1/compare", {"task": "translate", "source_language": "kn", "items": [{"id": "a", "text": MARKER}],
                                       "targets": [{"provider": "bhashini", "model": TRANSLATE_MODEL},
                                                   {"provider": "bhashini", "model": NMT_MODEL}]})
        bhashini.hooks.append(lambda p: status_answer(503))
        await env.translate(MARKER)                                                                    # 502
        bhashini.hooks.clear()
        await env.get("/v1/glossary/export", params={"format": "csv"})
    out = capsys.readouterr().out
    assert MARKER not in out and token not in out and "synthetic-token" not in out and "Bearer" not in out
    lines = parse_log_lines(out)
    by_id = {line["request_id"]: line for line in summaries(lines)}
    assert len(by_id) == len([line for line in lines if line.get("event") == "request"])          # one line per request
    for response in env.responses:
        line = by_id[response.headers["X-Request-ID"]]
        assert line["http_status"] == response.status_code
        assert line["level"] == ("error" if response.status_code >= 500 else "info")
    assert {line["endpoint"] for line in by_id.values()} >= {
        "POST /v1/glossary/entries", "PATCH /v1/glossary/entries/{entry_id}", "POST /v1/translate", "POST /v1/transliterate",
        "POST /v1/compare", "GET /v1/glossary/export"}


# ================================================================================================== the document and the checker
async def test_a_real_answer_of_every_documented_json_operation_validates_against_the_document(pg):
    """One call per documented operation with a 200 or 201 JSON answer; Env.call already checks each against its schema, this test makes
    sure that none of the operations was left out."""
    bhashini = FakeBhashini({FARMING: "Business"})

    def two_steps_and_detection(payload):
        """The answers of the two new operations: a detection step and a transliteration step followed by a translation step."""
        steps = [task["taskType"] for task in payload["pipelineTasks"]]
        inputs = texts_of(payload)
        if steps == ["txt-lang-detection"]:
            guess = {"langCode": "kn", "scriptCode": "Knda", "langScore": 0.97}
            return httpx.Response(200, json={"pipelineResponse": [{"output": [{"langPrediction": [guess]} for _ in inputs]}]})
        if steps == ["transliteration", "translation"]:
            return httpx.Response(200, json={"pipelineResponse": [
                {"output": [{"source": text, "target": [FARMING]} for text in inputs]},
                {"output": [{"source": FARMING, "target": "Business"} for _ in inputs]}]})
        return None

    bhashini.hooks.append(two_steps_and_detection)
    async with await Env.start(pg, bhashini=bhashini, ENABLE_COMPARE=True) as env:
        seen: set[tuple[str, str]] = set()

        async def hit(method, template, response, expected):
            assert response.status_code == expected, (method, template, response.status_code, response.text)
            seen.add((method, template))

        entry = await env.create_entry("farming", FARMING, wrong=["business"], ok=["agriculture"])
        await hit("POST", "/v1/glossary/entries", await env.post("/v1/glossary/entries", {
            "english_term": "rain", "language": "kn", "native_term": "ಮಳೆ"}), 201)
        await hit("GET", "/v1/glossary/entries", await env.get("/v1/glossary/entries"), 200)
        await hit("GET", "/v1/glossary/entries/{entry_id}", await env.get(f"/v1/glossary/entries/{entry['id']}"), 200)
        patched = await env.patch(f"/v1/glossary/entries/{entry['id']}", {"status": "ready"})
        await hit("PATCH", "/v1/glossary/entries/{entry_id}", patched, 200)
        await hit("GET", "/v1/glossary/export", await env.get("/v1/glossary/export", params={"format": "json"}), 200)
        export_id = (await env.get("/v1/glossary/export", params={"format": "json"})).json()["export_id"]
        await hit("POST", "/v1/glossary/export/confirm", await env.post("/v1/glossary/export/confirm", {"export_id": export_id}), 200)
        translated = await env.translate(FARMING, glossary="flag")
        await hit("POST", "/v1/translate", translated, 200)
        await hit("POST", "/v1/transliterate", await env.post("/v1/transliterate", {
            "provider": "bhashini", "model": TRANSLITERATE_MODEL, "source_language": "en", "target_language": "kn",
            "items": [{"id": "a", "text": "x"}]}), 200)
        romanized = await env.post("/v1/transliterate-translate", {
            "provider": "bhashini", "model": TRANSLATE_MODEL, "transliteration_model": TRANSLITERATE_MODEL, "source_language": "kn",
            "items": [{"id": "a", "text": "vyavasaya"}], "options": {"glossary": "flag"}})
        await hit("POST", "/v1/transliterate-translate", romanized, 200)
        await hit("POST", "/v1/detect-language", await env.post("/v1/detect-language", {
            "provider": "bhashini", "model": "bhashini/indic-lang-detection-all", "top_k": 2,
            "items": [{"id": "a", "text": FARMING}]}), 200)
        await hit("POST", "/v1/compare", await env.post("/v1/compare", {
            "task": "translate", "source_language": "kn", "items": [{"id": "a", "text": "x"}],
            "targets": [{"provider": "bhashini", "model": TRANSLATE_MODEL}, {"provider": "bhashini", "model": NMT_MODEL}]}), 200)
        await hit("GET", "/v1/providers", await env.get("/v1/providers"), 200)
        await hit("GET", "/v1/requests/{request_id}", await env.get(f"/v1/requests/{translated.json()['request_id']}"), 200)
        await hit("GET", "/health", await env.get("/health", service=None, tenant=None), 200)
        await hit("GET", "/ready", await env.get("/ready", service=None, tenant=None), 200)
        rain = (await env.get("/v1/glossary/entries", params={"q": "rain"})).json()["items"][0]["id"]
        await hit("DELETE", "/v1/glossary/entries/{entry_id}", await env.delete(f"/v1/glossary/entries/{rain}"), 204)
        documented = {(method.upper(), path) for path, operations in env.checker.document["paths"].items() for method in operations}
        assert seen == documented
        # the glossary action of the translate answer uses the documented alias 'from'
        assert translated.json()["results"][0]["glossary"][0]["from"] == "Business"
        assert romanized.json()["results"][0]["transliterated_text"] == FARMING
        assert romanized.json()["results"][0]["glossary"][0]["from"] == "Business"
        assert env.problems == []


def test_the_checker_catches_each_kind_of_drift():
    """The conformance check is only worth something when it fails on a wrong answer: prove it on the schemas of the document."""
    checker = OpenApiChecker()
    schema = checker.schema_for("POST", "/v1/translate", 200)
    good = {
        "request_id": "req_1", "provider": "bhashini", "model": "m", "source_language": "kn", "target_language": "en",
        "results": [{"id": "a", "status": "ok", "text": "t", "corrected": False, "glossary": []}],
        "usage": {"items": 1, "chars": 1, "failed": 0}, "glossary": {"applied": 0, "flagged": 0}}
    checker.validate(schema, good)

    def broken(**changes):
        value = {**good, **changes}
        for key in [k for k, v in changes.items() if v is ...]:
            del value[key]
        return value

    for label, bad in {
        "missing required": broken(request_id=...),
        "extra property": broken(surprise=1),
        "wrong type": broken(usage={"items": "1", "chars": 1, "failed": 0}),
        "bool is not an integer": broken(usage={"items": True, "chars": 1, "failed": 0}),
        "bad enum": broken(results=[{"id": "a", "status": "done"}]),
        "extra property deeper": broken(results=[{"id": "a", "status": "ok", "colour": "red"}]),
        "null where a string is required": broken(model=None),
        "not a list": broken(results={}),
    }.items():
        with pytest.raises(SchemaError):
            checker.validate(schema, bad)
        assert label
    patterned = {"type": "object", "properties": {"model": {"type": "string", "pattern": "^[a-z]+$"}}}
    checker.validate(patterned, {"model": "abc"})
    with pytest.raises(SchemaError):
        checker.validate(patterned, {"model": "ABC"})
    entry = checker.schema_for("GET", "/v1/requests/req_1", 200)
    with pytest.raises(SchemaError):
        checker.validate(entry, {"request_id": "r", "service_id": "not-a-uuid"})
    not_found = checker.schema_for("GET", "/v1/requests/req_1", 404)
    checker.validate(not_found, {"detail": "Request not found."})
    for wrong in ({"detail": ["a list"]}, {"detail": 5}, {}):
        with pytest.raises(SchemaError):
            checker.validate(not_found, wrong)
    assert checker.operation("GET", "/v1/nowhere") is None and checker.operation("DELETE", "/health") is None
