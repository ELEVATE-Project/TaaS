"""
End to end through the real pieces: the real auth against Postgres, the real Bhashini adapter (on a mock transport, no network), the real
database backed glossary, the real tracing, logging and request log. Only the provider's HTTP transport is a fake.
"""
from __future__ import annotations

import json

import httpx
from sqlalchemy import select
from sqlalchemy.exc import OperationalError

from tests.conftest import make_settings, requires_pg
from tests.helpers_auth import load_add_service
from tests.helpers_core import ok_body
from translation_service.db.models import RequestLog
from translation_service.main import create_app
from translation_service.providers.bhashini import BhashiniProvider
from translation_service.providers.registry import ProviderRegistry

pytestmark = requires_pg

FARMING = "ವ್ಯವಸಾಯ"
MARKER = "ZZ-MARKER-9f3a"      # text that must never reach a log line
TRANSLATE_MODEL = "bhashini/bodhan/Indic-trans-v4"


def bhashini_says(outputs: dict[str, str] | None = None, status: int = 200):
    """A fake Bhashini: answers every text with `outputs[text]` when given, otherwise 'EN:<text>'."""
    def handler(request: httpx.Request) -> httpx.Response:
        texts = [i["source"] for i in json.loads(request.content)["inputData"]["input"]]
        if status != 200:
            return httpx.Response(status, content=b"")
        mapped = [(outputs or {}).get(t, f"EN:{t}") for t in texts]
        return httpx.Response(200, content=ok_body(mapped))
    return handler


async def build(pg, handler, *, glossary_applier=None, **settings_overrides):
    settings = make_settings(REQUEST_LOG_DB=True, PROVIDER_RETRY_BACKOFF_SECONDS=0, BHASHINI_MAX_RETRIES=0, **settings_overrides)
    registry = ProviderRegistry({"bhashini": BhashiniProvider(settings, transport=httpx.MockTransport(handler))})
    app = create_app(settings, sessionmaker=pg.sessionmaker, registry=registry, glossary_applier=glossary_applier)
    admin = load_add_service()
    async with pg.sessionmaker() as session:
        await admin.create_tenant(session, "mitra", "Mitra")
    async with pg.sessionmaker() as session:
        await admin.create_tenant(session, "katha", "Katha")
    async with pg.sessionmaker() as session:
        _, token_a = await admin.create_service(session, "analytics", ["mitra"])
    async with pg.sessionmaker() as session:
        _, token_b = await admin.create_service(session, "other", ["katha"])
    return app, token_a, token_b


def headers(token: str, tenant: str = "mitra", **extra) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}", "X-Tenant-Id": tenant, **extra}


def client(app) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


def body(*texts: str, **extra) -> dict:
    return {"provider": "bhashini", "model": TRANSLATE_MODEL, "source_language": "kn",
            "items": [{"id": f"i{n}", "text": t} for n, t in enumerate(texts)], **extra}


async def test_translate_end_to_end_with_real_auth_and_request_log(pg):
    app, token, _ = await build(pg, bhashini_says())
    async with client(app) as c:
        r = await c.post("/v1/translate", headers=headers(token, **{"X-Request-ID": "caller-42"}), json=body(FARMING))
    assert r.status_code == 200, r.text
    payload = r.json()
    assert payload["results"] == [{"id": "i0", "status": "ok", "text": f"EN:{FARMING}", "corrected": False, "glossary": []}]
    assert payload["request_id"] == r.headers["X-Request-ID"] and payload["request_id"].startswith("req_")
    async with pg.sessionmaker() as session:
        rows = (await session.execute(select(RequestLog))).scalars().all()
    assert len(rows) == 1
    row = rows[0]
    assert (row.request_id, row.tenant_id, row.endpoint, row.provider, row.model) == (
        payload["request_id"], "mitra", "POST /v1/translate", "bhashini", TRANSLATE_MODEL)
    assert (row.items, row.chars, row.failed_items, row.http_status, row.caller_trace_id) == (1, len(FARMING), 0, 200, "caller-42")


async def test_the_glossary_corrects_the_known_wrong_word_through_the_real_applier(pg):
    app, token, _ = await build(pg, bhashini_says({FARMING: "Business"}))
    async with client(app) as c:
        created = await c.post("/v1/glossary/entries", headers=headers(token), json={
            "english_term": "farming", "language": "kn", "native_term": FARMING, "also_ok": ["agriculture"],
            "wrong_english": ["business"]})
        assert created.status_code == 201, created.text
        entry_id = created.json()["id"]
        uncorrected = await c.post("/v1/translate", headers=headers(token), json=body(FARMING, options={"glossary": "replace"}))
        assert uncorrected.json()["results"][0]["text"] == "Business"      # a draft entry never acts
        assert (await c.patch(f"/v1/glossary/entries/{entry_id}", headers=headers(token), json={"status": "ready"})).status_code == 200
        corrected = await c.post("/v1/translate", headers=headers(token), json=body(FARMING, options={"glossary": "replace"}))
        flagged = await c.post("/v1/translate", headers=headers(token), json=body(FARMING, options={"glossary": "flag"}))
        off = await c.post("/v1/translate", headers=headers(token), json=body(FARMING))
    result = corrected.json()["results"][0]
    assert (result["text"], result["status"], result["corrected"]) == ("Farming", "ok", True)
    assert result["glossary"][0]["action"] == "replaced" and result["glossary"][0]["from"] == "Business"    # as found in the output
    assert result["glossary"][0]["to"] == "Farming" and result["glossary"][0]["term"] == "farming"    # the capital is kept
    assert corrected.json()["glossary"]["applied"] == 1 and corrected.json()["glossary"]["version"] is not None
    assert (flagged.json()["results"][0]["status"], flagged.json()["results"][0]["text"]) == ("needs_review", "Business")
    assert off.json()["results"][0]["text"] == "Business"


async def test_a_tenant_cannot_use_another_tenants_glossary_or_read_its_requests(pg):
    app, token_a, token_b = await build(pg, bhashini_says({FARMING: "Business"}))
    async with client(app) as c:
        created = await c.post("/v1/glossary/entries", headers=headers(token_a), json={
            "english_term": "farming", "language": "kn", "native_term": FARMING, "wrong_english": ["business"]})
        await c.patch(f"/v1/glossary/entries/{created.json()['id']}", headers=headers(token_a), json={"status": "ready"})
        mine = await c.post("/v1/translate", headers=headers(token_a), json=body(FARMING))
        theirs = await c.post("/v1/translate", headers=headers(token_b, "katha"), json=body(FARMING, options={"glossary": "replace"}))
        peek = await c.get(f"/v1/requests/{mine.json()['request_id']}", headers=headers(token_b, "katha"))
        own = await c.get(f"/v1/requests/{mine.json()['request_id']}", headers=headers(token_a))
        listing = await c.get("/v1/glossary/entries", headers=headers(token_b, "katha"))
    assert theirs.json()["results"][0]["text"] == "Business"          # katha has no entry
    assert peek.status_code == 404 and own.status_code == 200
    assert listing.json()["items"] == [] and listing.json()["total"] == 0


async def test_the_auth_errors_come_from_the_real_dependency(pg):
    app, token, _ = await build(pg, bhashini_says())
    async with client(app) as c:
        none = await c.post("/v1/translate", json=body("x"))
        wrong = await c.post("/v1/translate", headers=headers("svc_" + "x" * 43), json=body("x"))
        no_tenant = await c.post("/v1/translate", headers={"Authorization": f"Bearer {token}"}, json=body("x"))
        not_granted = await c.post("/v1/translate", headers=headers(token, "katha"), json=body("x"))
        health = await c.get("/health")
    assert (none.status_code, none.json()["detail"]) == (401, "Missing or malformed Authorization header.")
    assert (wrong.status_code, wrong.json()["detail"]) == (401, "Invalid bearer token.")
    assert (no_tenant.status_code, no_tenant.json()["detail"]) == (400, "Missing X-Tenant-Id header.")
    assert (not_granted.status_code, not_granted.json()["detail"]) == (
        403, "Service is not authorised to act on behalf of tenant 'katha'.")
    assert health.status_code == 200
    for r in (none, wrong, no_tenant, not_granted):
        assert r.headers["X-Request-ID"].startswith("req_")


async def test_a_provider_outage_is_a_502_and_is_recorded(pg):
    app, token, _ = await build(pg, bhashini_says(status=503))
    async with client(app) as c:
        r = await c.post("/v1/translate", headers=headers(token), json=body("x"))
    assert r.status_code == 502
    assert token not in r.text
    async with pg.sessionmaker() as session:
        row = (await session.execute(select(RequestLog))).scalars().one()
    assert (row.http_status, row.error_kind, row.failed_items) == (502, "service", 1)


async def test_a_glossary_database_failure_is_a_503_when_the_glossary_was_asked_for(pg):
    class BrokenApplier:
        async def apply(self, **kwargs):
            raise OperationalError("select 1", {}, Exception("database is down"))

    app, token, _ = await build(pg, bhashini_says(), glossary_applier=BrokenApplier())
    async with client(app) as c:
        asked = await c.post("/v1/translate", headers=headers(token), json=body("x", options={"glossary": "flag"}))
        not_asked = await c.post("/v1/translate", headers=headers(token), json=body("x"))
    assert asked.status_code == 503 and "glossary" in asked.json()["detail"].lower()
    assert "database is down" not in asked.text
    assert not_asked.status_code == 200


async def test_no_request_text_token_or_provider_detail_reaches_the_logs(pg, capsys):
    app, token, _ = await build(pg, bhashini_says())
    async with client(app) as c:
        await c.post("/v1/translate", headers=headers(token, **{"traceparent": "00-" + "a" * 32 + "-" + "b" * 16 + "-01"}),
                     json=body(MARKER, MARKER + " two", options={"glossary": "flag"}))
        await c.post("/v1/translate", headers=headers("svc_" + "y" * 43), json=body(MARKER))
        await c.post("/v1/transliterate", headers=headers(token), json={
            "provider": "bhashini", "model": "ai4bharat/indicxlit--cpu-fsv2", "source_language": "en", "target_language": "kn",
            "items": [{"id": "t", "text": MARKER}]})
    logs = capsys.readouterr().out
    lines = [json.loads(line) for line in logs.splitlines() if line.startswith("{")]
    summaries = [line for line in lines if line.get("event") == "request"]
    assert len(summaries) == 3
    assert MARKER not in logs
    assert token not in logs and "Bearer" not in logs and "synthetic-token" not in logs
    ok = [s for s in summaries if s["http_status"] == 200][0]
    assert ok["tenant_id"] == "mitra" and ok["items"] == 2 and ok["provider"] == "bhashini"
