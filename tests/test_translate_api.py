"""POST /v1/translate, POST /v1/transliterate and GET /v1/providers on the real app with fake providers and a fake glossary."""
from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field

import httpx
import pytest
from sqlalchemy.exc import SQLAlchemyError
from starlette.middleware.base import BaseHTTPMiddleware

from tests.conftest import TEST_AUTH, make_settings
from tests.helpers_core import HI, KN, TRANSLATION_MODEL, TRANSLITERATION_MODEL, FakeGlossary, FakeProvider, Script, ok_body
from translation_service.errors import ERROR_AUTH, ERROR_BAD_REQUEST, ERROR_QUOTA, ERROR_SERVICE, ProviderError
from translation_service.glossary.apply import GlossaryResult
from translation_service.main import create_app
from translation_service.providers.base import Task
from translation_service.providers.bhashini import BhashiniProvider
from translation_service.providers.registry import ProviderRegistry, build_registry
from translation_service.schemas import GlossaryAction
from translation_service.tracing import RequestSummary

TOKEN = "synthetic-token"


@dataclass
class Api:
    client: httpx.AsyncClient
    provider: FakeProvider
    glossary: FakeGlossary
    summaries: list[RequestSummary] = field(default_factory=list)

    async def translate(self, **body):
        return await self.client.post("/v1/translate", json=self._body(body))

    async def transliterate(self, **body):
        return await self.client.post("/v1/transliterate", json=self._body(body))

    @staticmethod
    def _body(body: dict) -> dict:
        base = {"provider": "bhashini", "model": TRANSLATION_MODEL, "source_language": "kn", "items": [{"id": "a", "text": KN}]}
        return {**base, **body}

    @property
    def summary(self) -> RequestSummary:
        return self.summaries[-1]


@pytest.fixture
async def make_api(override_auth):
    """`make_api(provider=..., glossary=..., **settings)` -> Api. The fake provider is registered as 'bhashini'."""
    opened: list[httpx.AsyncClient] = []

    def build(provider: FakeProvider | None = None, glossary: FakeGlossary | None = None, **settings) -> Api:
        provider = provider if provider is not None else FakeProvider(
            name="bhashini", translation_models=(TRANSLATION_MODEL,), transliteration_models=(TRANSLITERATION_MODEL,))
        glossary = glossary if glossary is not None else FakeGlossary()
        app = create_app(make_settings(**settings), registry=ProviderRegistry({"bhashini": provider}), glossary_applier=glossary)
        override_auth(app)
        summaries: list[RequestSummary] = []

        class Capture(BaseHTTPMiddleware):
            async def dispatch(self, request, call_next):
                response = await call_next(request)
                summaries.append(request.state.summary)
                return response

        app.add_middleware(Capture)
        client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")
        opened.append(client)
        return Api(client, provider, glossary, summaries)

    yield build
    for client in opened:
        await client.aclose()


# --- translate: the happy path ---------------------------------------------------------------------------------------------------

async def test_translate_returns_one_result_per_item_with_usage(make_api):
    api = make_api()
    response = await api.translate(items=[{"id": "sub-1:4", "text": KN}, {"id": "sub-1:6", "text": HI}], source_language="kn")
    assert response.status_code == 200
    body = response.json()
    assert body["request_id"].startswith("req_") and body["request_id"] == response.headers["X-Request-ID"]
    assert (body["provider"], body["model"]) == ("bhashini", TRANSLATION_MODEL)
    assert (body["source_language"], body["target_language"]) == ("kn", "en")
    assert body["results"] == [{"id": "sub-1:4", "status": "ok", "text": f"EN:{KN}", "corrected": False, "glossary": []},
                               {"id": "sub-1:6", "status": "ok", "text": f"EN:{HI}", "corrected": False, "glossary": []}]
    assert body["usage"] == {"items": 2, "chars": len(KN) + len(HI), "failed": 0}
    assert body["glossary"] == {"applied": 0, "flagged": 0}


async def test_translate_passes_languages_and_model_to_the_provider(make_api):
    api = make_api()
    await api.translate(source_language="hi", target_language="kn")
    assert api.provider.calls == [(Task.TRANSLATE, [KN])]


async def test_transliterate_uses_the_transliteration_model_and_call(make_api):
    api = make_api()
    response = await api.transliterate(model=TRANSLITERATION_MODEL, source_language="en", target_language="kn",
                                       items=[{"id": "p1", "text": "mysuru"}])
    assert response.status_code == 200
    assert response.json()["results"] == [{"id": "p1", "status": "ok", "text": "EN:mysuru", "corrected": False, "glossary": []}]
    assert api.provider.calls == [(Task.TRANSLITERATE, ["mysuru"])]


# --- provider and model resolution ----------------------------------------------------------------------------------------------

async def test_the_service_default_is_used_when_the_request_names_no_provider(make_api):
    api = make_api(DEFAULT_TRANSLATION_PROVIDER="bhashini", DEFAULT_TRANSLATION_MODEL=TRANSLATION_MODEL)
    response = await api.client.post("/v1/translate", json={"source_language": "kn", "items": [{"id": "a", "text": KN}]})
    assert response.status_code == 200
    assert (response.json()["provider"], response.json()["model"]) == ("bhashini", TRANSLATION_MODEL)
    assert (api.summary.provider, api.summary.model) == ("bhashini", TRANSLATION_MODEL)


async def test_the_transliteration_default_is_separate(make_api):
    api = make_api(DEFAULT_TRANSLITERATION_PROVIDER="bhashini", DEFAULT_TRANSLITERATION_MODEL=TRANSLITERATION_MODEL)
    response = await api.client.post("/v1/transliterate", json={"source_language": "en", "target_language": "kn",
                                                                   "items": [{"id": "a", "text": "mysuru"}]})
    assert response.status_code == 200 and response.json()["model"] == TRANSLITERATION_MODEL
    missing = await api.client.post("/v1/translate", json={"source_language": "kn", "items": [{"id": "a", "text": KN}]})
    assert missing.status_code == 422        # the translation task has no default


@pytest.mark.parametrize("path, task", [("/v1/translate", "translation"), ("/v1/transliterate", "transliteration")])
async def test_no_provider_and_no_default_is_a_422_that_says_so(make_api, path, task):
    api = make_api()
    response = await api.client.post(path, json={"source_language": "kn", "items": [{"id": "a", "text": KN}]})
    assert response.status_code == 422
    assert response.json()["detail"] == f"provider and model are required (no default is configured for {task})"
    assert api.provider.calls == []


async def test_provider_without_model_is_rejected_by_the_schema(make_api):
    response = await make_api().client.post("/v1/translate", json={"provider": "bhashini", "source_language": "kn",
                                                                      "items": [{"id": "a", "text": KN}]})
    assert response.status_code == 422


async def test_a_provider_that_is_not_enabled_is_a_422(make_api):
    api = make_api()
    response = await api.translate(provider="google", model="general/nmt")
    assert response.status_code == 422
    assert response.json()["detail"] == "provider 'google' is not enabled"
    assert api.provider.calls == []


async def test_a_model_outside_the_allow_list_is_a_422(make_api):
    api = make_api()
    response = await api.translate(model="vendor/other-model")
    assert response.status_code == 422
    assert response.json()["detail"] == "model 'vendor/other-model' is not allowed for translation on bhashini"
    assert api.provider.calls == []


async def test_a_translation_model_is_not_allowed_for_transliteration_and_the_other_way_round(make_api):
    api = make_api()
    response = await api.transliterate(model=TRANSLATION_MODEL, source_language="en", target_language="kn")
    assert response.json()["detail"] == f"model '{TRANSLATION_MODEL}' is not allowed for transliteration on bhashini"
    response = await api.translate(model=TRANSLITERATION_MODEL)
    assert response.json()["detail"] == f"model '{TRANSLITERATION_MODEL}' is not allowed for translation on bhashini"


async def test_an_unsupported_language_pair_is_a_422_that_names_the_pair(make_api):
    api = make_api(provider=FakeProvider(name="bhashini", translation_models=(TRANSLATION_MODEL,), supported=False))
    response = await api.translate(source_language="kn", target_language="hi")
    assert response.status_code == 422
    assert response.json()["detail"] == (
        f"language pair kn -> hi is not supported by model '{TRANSLATION_MODEL}' on bhashini for translation")


async def test_source_equal_to_target_is_a_422(make_api):
    response = await make_api().translate(source_language="kn", target_language="kn")
    assert response.status_code == 422 and "kn -> kn" in response.json()["detail"]


async def test_too_many_items_is_a_422(make_api):
    api = make_api(MAX_ITEMS_PER_REQUEST=2)
    items = [{"id": f"i{n}", "text": KN} for n in range(3)]
    response = await api.translate(items=items)
    assert response.status_code == 422
    assert response.json()["detail"] == "too many items: 3 (the maximum is 2)"
    assert api.provider.calls == []
    assert (await api.translate(items=items[:2])).status_code == 200


# --- the schema rejects bad bodies ------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("items", [
    [{"id": "a", "text": KN}, {"id": "a", "text": HI}],        # ids must be unique
    [{"id": "a", "text": ""}],
    [{"id": "a", "text": "   "}],
    [{"id": "", "text": KN}],
    [],
])
async def test_the_schema_rejects_bad_items_before_any_call(make_api, items):
    api = make_api()
    response = await api.translate(items=items)
    assert response.status_code == 422
    assert api.provider.calls == []


async def test_unknown_fields_are_rejected(make_api):
    assert (await make_api().translate(surprise=1)).status_code == 422


async def test_transliterate_takes_no_glossary_option(make_api):
    assert (await make_api().transliterate(model=TRANSLITERATION_MODEL, options={"glossary": "replace"})).status_code == 422


# --- partial failure ---------------------------------------------------------------------------------------------------------------

async def test_a_failed_item_is_returned_with_a_200_and_counted(make_api):
    api = make_api(MAX_TEXT_CHARS=10)
    long_text = "y" * 11
    response = await api.translate(items=[{"id": "ok", "text": KN}, {"id": "long", "text": long_text}])
    assert response.status_code == 200
    body = response.json()
    assert body["results"][0]["status"] == "ok"
    assert body["results"][1] == {"id": "long", "status": "failed", "corrected": False, "glossary": [],
                                  "error": {"kind": "bad_request", "message": "text is longer than 10 characters"}}
    assert "text" not in body["results"][1]
    assert body["usage"] == {"items": 2, "chars": len(KN) + 11, "failed": 1}
    assert long_text not in response.text
    assert api.summary.failed_items == 1


async def test_a_bad_text_in_a_batch_is_isolated_by_the_core(make_api):
    def handler(task, texts):
        if "bad" in texts and len(texts) > 1:
            raise ProviderError("HTTP 400", ERROR_BAD_REQUEST)
        if texts == ["bad"]:
            raise ProviderError("HTTP 422", ERROR_BAD_REQUEST)
        return [f"EN:{t}" for t in texts]

    api = make_api(provider=FakeProvider(name="bhashini", translation_models=(TRANSLATION_MODEL,), handler=handler))
    response = await api.translate(items=[{"id": "a", "text": "fine"}, {"id": "b", "text": "bad"}])
    assert response.status_code == 200
    assert [r["status"] for r in response.json()["results"]] == ["ok", "failed"]
    assert response.json()["results"][1]["error"] == {"kind": "bad_request", "message": "HTTP 422"}


# --- provider failures of the whole request ---------------------------------------------------------------------------------------

@pytest.mark.parametrize("kind, status", [(ERROR_SERVICE, 502), (ERROR_AUTH, 502), (ERROR_QUOTA, 503)])
async def test_a_provider_outage_is_a_502_or_a_503_and_sets_the_error_kind(make_api, kind, status):
    def handler(task, texts):
        raise ProviderError("HTTP 599 (gave up after 4 attempt(s))", kind)

    api = make_api(provider=FakeProvider(name="bhashini", translation_models=(TRANSLATION_MODEL,), handler=handler))
    response = await api.translate(items=[{"id": "a", "text": KN}, {"id": "b", "text": HI}])
    assert response.status_code == status
    assert response.json() == {"detail": "provider 'bhashini' is unavailable: HTTP 599 (gave up after 4 attempt(s))"}
    assert api.summary.error_kind == kind and api.summary.failed_items == 2


async def test_a_transliteration_outage_is_a_502_too(make_api):
    def handler(task, texts):
        raise ProviderError("HTTP 503", ERROR_SERVICE)

    api = make_api(provider=FakeProvider(name="bhashini", transliteration_models=(TRANSLITERATION_MODEL,), handler=handler))
    response = await api.transliterate(model=TRANSLITERATION_MODEL, source_language="en", target_language="kn")
    assert response.status_code == 502


async def test_a_rejected_token_through_the_real_adapter_is_a_502_without_the_token_or_texts_in_the_answer(override_auth):
    script = Script([(401, f"bad token {TOKEN} {KN}".encode())])
    settings = make_settings(BHASHINI_TOKEN=TOKEN)
    provider = BhashiniProvider(settings, transport=script.transport())
    app = override_auth(create_app(settings, registry=ProviderRegistry({"bhashini": provider}), glossary_applier=FakeGlossary()))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post("/v1/translate", json={"provider": "bhashini", "model": TRANSLATION_MODEL, "source_language": "kn",
                                                            "items": [{"id": "a", "text": KN}]})
    assert response.status_code == 502
    assert response.json() == {"detail": "provider 'bhashini' is unavailable: HTTP 401"}
    assert TOKEN not in response.text and KN not in response.text
    await provider.aclose()


async def test_a_successful_translation_through_the_real_adapter(override_auth):
    script = Script([(200, ok_body(["farming"]))])
    settings = make_settings(BHASHINI_TOKEN=TOKEN)
    provider = BhashiniProvider(settings, transport=script.transport())
    app = override_auth(create_app(settings, registry=ProviderRegistry({"bhashini": provider}), glossary_applier=FakeGlossary()))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post("/v1/translate", json={"provider": "bhashini", "model": TRANSLATION_MODEL, "source_language": "kn",
                                                            "items": [{"id": "a", "text": KN}]})
    assert response.status_code == 200
    assert response.json()["results"][0]["text"] == "farming"
    assert TOKEN not in response.text
    await provider.aclose()


# --- request summary ----------------------------------------------------------------------------------------------------------------

async def test_the_request_summary_is_filled_without_texts(make_api):
    api = make_api()
    await api.translate(items=[{"id": "a", "text": KN}, {"id": "b", "text": HI}], trace={"caller_trace_id": "abc-123"})
    summary = api.summary
    assert summary.provider == "bhashini" and summary.model == TRANSLATION_MODEL
    assert (summary.source_language, summary.target_language) == ("kn", "en")
    assert summary.items == 2 and summary.chars == len(KN) + len(HI) and summary.failed_items == 0
    assert summary.caller_trace_id == "abc-123" and summary.error_kind is None
    assert (summary.tenant_id, summary.service_id) == (TEST_AUTH.tenant_id, str(TEST_AUTH.service_id))
    assert summary.endpoint == "POST /v1/translate"
    assert KN not in repr(summary)


async def test_a_rejected_request_still_records_what_was_asked(make_api):
    api = make_api()
    await api.translate(provider="google", model="general/nmt", trace={"caller_trace_id": "t-9"})
    summary = api.summary
    assert (summary.provider, summary.items, summary.caller_trace_id) == ("google", 1, "t-9")
    assert summary.error_kind == ERROR_BAD_REQUEST


async def test_the_transliterate_summary_has_its_own_endpoint(make_api):
    api = make_api()
    await api.transliterate(model=TRANSLITERATION_MODEL, source_language="en", target_language="kn")
    assert api.summary.endpoint == "POST /v1/transliterate"


# --- glossary --------------------------------------------------------------------------------------------------------------------------

def replaced(item_id: str, text: str) -> GlossaryResult:
    action = GlossaryAction(entry_id="e1", term="farming", action="replaced", from_text="business", to_text="farming")
    return GlossaryResult(id=item_id, text=text, status="ok", corrected=True, actions=[action])


def flagged(item_id: str, text: str) -> GlossaryResult:
    action = GlossaryAction(entry_id="e1", term="farming", action="flagged")
    return GlossaryResult(id=item_id, text=text, status="needs_review", corrected=False, actions=[action])


async def test_glossary_off_never_calls_the_applier(make_api):
    api = make_api()
    response = await api.translate(options={"glossary": "off"})
    assert response.status_code == 200 and api.glossary.calls == []
    assert (await api.translate()).json()["glossary"] == {"applied": 0, "flagged": 0}


@pytest.mark.parametrize("mode", ["flag", "replace"])
async def test_the_glossary_is_called_once_with_the_mode_the_tenant_and_the_ok_items(make_api, mode):
    api = make_api(glossary=FakeGlossary())
    await api.translate(items=[{"id": "a", "text": KN}, {"id": "b", "text": HI}], source_language="kn", options={"glossary": mode})
    (call,) = api.glossary.calls
    assert (call["tenant_id"], call["mode"], call["source_language"]) == ("test-tenant", mode, "kn")
    assert [(i.id, i.source_text, i.output_text) for i in call["items"]] == [("a", KN, f"EN:{KN}"), ("b", HI, f"EN:{HI}")]


async def test_replace_merges_the_corrected_text_and_actions_and_reports_the_counts(make_api):
    api = make_api(glossary=FakeGlossary({"a": replaced("a", "farming is good")}, version="2026-12-15T10:00:00Z"))
    response = await api.translate(items=[{"id": "a", "text": KN}, {"id": "b", "text": HI}], options={"glossary": "replace"})
    body = response.json()
    first, second = body["results"]
    assert first["text"] == "farming is good" and first["corrected"] is True and first["status"] == "ok"
    assert first["glossary"] == [{"entry_id": "e1", "term": "farming", "action": "replaced", "from": "business", "to": "farming"}]
    assert second["text"] == f"EN:{HI}" and second["corrected"] is False and second["glossary"] == []
    assert body["glossary"] == {"version": "2026-12-15T10:00:00Z", "applied": 1, "flagged": 0}


async def test_flag_marks_the_item_for_review_and_counts_it(make_api):
    api = make_api(glossary=FakeGlossary({"b": flagged("b", f"EN:{HI}")}))
    response = await api.translate(items=[{"id": "a", "text": KN}, {"id": "b", "text": HI}], options={"glossary": "flag"})
    body = response.json()
    assert [r["status"] for r in body["results"]] == ["ok", "needs_review"]
    assert body["results"][1]["glossary"] == [{"entry_id": "e1", "term": "farming", "action": "flagged"}]
    assert body["glossary"] == {"version": "v-test", "applied": 0, "flagged": 1}


async def test_failed_items_are_not_sent_to_the_glossary_and_stay_failed(make_api):
    api = make_api(MAX_TEXT_CHARS=10, glossary=FakeGlossary({"ok": replaced("ok", "farming")}))
    response = await api.translate(items=[{"id": "ok", "text": KN}, {"id": "long", "text": "y" * 11}], options={"glossary": "replace"})
    (call,) = api.glossary.calls
    assert [i.id for i in call["items"]] == ["ok"]
    results = response.json()["results"]
    assert results[0]["text"] == "farming" and results[1]["status"] == "failed" and results[1]["corrected"] is False
    assert response.json()["usage"]["failed"] == 1


async def test_the_glossary_is_not_called_when_nothing_translated(make_api):
    api = make_api(MAX_TEXT_CHARS=5)
    response = await api.translate(items=[{"id": "long", "text": "y" * 6}], options={"glossary": "replace"})
    assert response.status_code == 200 and api.glossary.calls == []
    assert response.json()["glossary"] == {"applied": 0, "flagged": 0}


async def test_no_glossary_call_when_the_provider_is_down(make_api):
    def handler(task, texts):
        raise ProviderError("HTTP 503", ERROR_SERVICE)

    api = make_api(provider=FakeProvider(name="bhashini", translation_models=(TRANSLATION_MODEL,), handler=handler))
    assert (await api.translate(options={"glossary": "replace"})).status_code == 502
    assert api.glossary.calls == []


@pytest.mark.parametrize("mode", ["flag", "replace"])
async def test_the_glossary_needs_english_output_and_is_refused_before_any_call(make_api, mode):
    api = make_api()
    response = await api.translate(target_language="hi", options={"glossary": mode})
    assert response.status_code == 422
    assert response.json()["detail"] == "options.glossary applies only when target_language is 'en'"
    assert api.provider.calls == [] and api.glossary.calls == []
    assert api.summary.error_kind == ERROR_BAD_REQUEST


async def test_a_translation_to_another_language_without_the_glossary_is_fine(make_api):
    api = make_api()
    assert (await api.translate(target_language="hi", options={"glossary": "off"})).status_code == 200
    assert (await api.translate(target_language="hi")).status_code == 200


async def test_a_request_where_every_call_timed_out_is_a_502(make_api):
    api = make_api(provider=FakeProvider(name="bhashini", translation_models=(TRANSLATION_MODEL,), delay=5.0),
                   REQUEST_TIMEOUT_SECONDS=0.1, BHASHINI_TIMEOUT_SECONDS=0.1, GOOGLE_TIMEOUT_SECONDS=0.1)
    response = await api.translate()
    assert response.status_code == 502
    assert response.json() == {"detail": "provider 'bhashini' is unavailable: request timeout"}
    assert api.summary.error_kind == ERROR_SERVICE


@pytest.mark.parametrize("failure", [ConnectionRefusedError("down"), TimeoutError("slow"), SQLAlchemyError("db")])
async def test_an_unreachable_glossary_database_is_a_503_with_the_specific_message(make_api, failure):
    api = make_api(glossary=FakeGlossary(raises=failure))
    response = await api.translate(options={"glossary": "replace"})
    assert response.status_code == 503
    assert response.json() == {"detail": "The glossary is unavailable; retry, or send the request with options.glossary 'off'."}
    assert api.summary.error_kind == ERROR_SERVICE


# --- caller trace id ---------------------------------------------------------------------------------------------------------------

async def test_the_caller_trace_id_of_the_body_is_on_the_log_lines_of_the_request(make_api, capsys):
    def handler(task, texts):
        if len(texts) > 1:
            raise ProviderError("HTTP 400", ERROR_BAD_REQUEST)       # makes the core log a warning during the request
        return [f"EN:{t}" for t in texts]

    api = make_api(provider=FakeProvider(name="bhashini", translation_models=(TRANSLATION_MODEL,), handler=handler))
    capsys.readouterr()
    await api.translate(items=[{"id": "a", "text": KN}, {"id": "b", "text": HI}], trace={"caller_trace_id": "body-trace-1"})
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.startswith("{")]
    warnings = [line for line in lines if line["event"] == "batch_rejected_retrying_one_by_one"]
    assert len(warnings) == 1 and warnings[0]["caller_trace_id"] == "body-trace-1"


async def test_the_caller_trace_id_of_the_body_is_on_the_log_lines_of_a_compare_request(override_auth, tmp_path, capsys):
    key = tmp_path / "key.json"
    key.write_text("{}")

    def rejecting(task, texts):
        if len(texts) > 1:
            raise ProviderError("HTTP 400", ERROR_BAD_REQUEST)
        return [f"EN:{t}" for t in texts]

    one = FakeProvider(name="bhashini", translation_models=(TRANSLATION_MODEL,), handler=rejecting)
    two = FakeProvider(name="google", translation_models=("general/nmt",))
    settings = make_settings(ALLOWED_PROVIDERS="bhashini,google", GOOGLE_PROJECT_ID="p", GOOGLE_APPLICATION_CREDENTIALS=str(key),
                             ENABLE_COMPARE=True)
    app = override_auth(create_app(settings, registry=ProviderRegistry({"bhashini": one, "google": two}), glossary_applier=FakeGlossary()))
    capsys.readouterr()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post("/v1/compare", json={
            "task": "translate", "source_language": "kn", "trace": {"caller_trace_id": "body-trace-2"},
            "items": [{"id": "a", "text": KN}, {"id": "b", "text": HI}],
            "targets": [{"provider": "bhashini", "model": TRANSLATION_MODEL}, {"provider": "google", "model": "general/nmt"}]})
    assert response.status_code == 200
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.startswith("{")]
    warnings = [line for line in lines if line["event"] == "batch_rejected_retrying_one_by_one"]
    assert len(warnings) == 1 and warnings[0]["caller_trace_id"] == "body-trace-2"


# --- one limiter per provider ------------------------------------------------------------------------------------------------------

async def test_a_provider_that_hangs_with_all_its_slots_taken_does_not_slow_another_provider(override_auth, tmp_path):
    key = tmp_path / "key.json"
    key.write_text("{}")
    release = asyncio.Event()

    class Hanging(FakeProvider):
        async def translate(self, texts, source, target, model):
            self.calls.append((Task.TRANSLATE, list(texts)))
            await release.wait()
            return [f"EN:{t}" for t in texts]

    slow = Hanging(name="bhashini", translation_models=(TRANSLATION_MODEL,), batch_size=1)
    fast = FakeProvider(name="google", translation_models=("general/nmt",))
    settings = make_settings(ALLOWED_PROVIDERS="bhashini,google", GOOGLE_PROJECT_ID="p", GOOGLE_APPLICATION_CREDENTIALS=str(key),
                             MAX_CONCURRENT_PROVIDER_CALLS=1)
    registry = ProviderRegistry({"bhashini": slow, "google": fast})
    app = override_auth(create_app(settings, registry=registry, glossary_applier=FakeGlossary()))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        blocked = asyncio.create_task(client.post("/v1/translate", json={
            "provider": "bhashini", "model": TRANSLATION_MODEL, "source_language": "kn",
            "items": [{"id": "a", "text": KN}, {"id": "b", "text": HI}]}))
        while len(slow.calls) == 0:
            await asyncio.sleep(0.005)
        other = await asyncio.wait_for(client.post("/v1/translate", json={
            "provider": "google", "model": "general/nmt", "source_language": "kn", "items": [{"id": "a", "text": KN}]}), timeout=2)
        assert other.status_code == 200 and other.json()["results"][0]["text"] == f"EN:{KN}"
        assert not blocked.done()
        release.set()
        assert (await blocked).status_code == 200


# --- GET /v1/providers -----------------------------------------------------------------------------------------------------------------

async def test_providers_lists_models_languages_defaults_and_limits(override_auth):
    settings = make_settings(DEFAULT_TRANSLATION_PROVIDER="bhashini", DEFAULT_TRANSLATION_MODEL=TRANSLATION_MODEL, ENABLE_COMPARE=True,
                             MAX_ITEMS_PER_REQUEST=50, MAX_TEXT_CHARS=1000, MAX_REQUEST_BYTES=2048)
    app = override_auth(create_app(settings, registry=build_registry(settings), glossary_applier=FakeGlossary()))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/v1/providers")
    assert response.status_code == 200
    body = response.json()
    assert body["limits"] == {"max_items_per_request": 50, "max_text_chars": 1000, "max_request_bytes": 2048, "enable_compare": True}
    assert body["defaults"] == {"translation": {"provider": "bhashini", "model": TRANSLATION_MODEL}, "transliteration": None,
                                "detection": None}
    (bhashini,) = body["providers"]
    assert bhashini["name"] == "bhashini"
    translation = {m["model"]: m["languages"] for m in bhashini["tasks"]["translation"]}
    assert list(translation) == list(settings.bhashini_translation_models)
    assert "kn" in translation[TRANSLATION_MODEL] and len(translation[TRANSLATION_MODEL]) == 19
    assert [m["model"] for m in bhashini["tasks"]["transliteration"]] == [TRANSLITERATION_MODEL]
    assert [m["model"] for m in bhashini["tasks"]["detection"]] == list(settings.bhashini_detection_models)
    assert all(m["languages"] is None for m in bhashini["tasks"]["detection"])
    assert bhashini["transliterate_translate"] is True
    assert TOKEN not in response.text


async def test_providers_shows_null_only_for_a_model_whose_languages_are_not_listed(make_api):
    api = make_api()
    body = (await api.client.get("/v1/providers")).json()
    assert body["providers"] == [{"name": "bhashini", "tasks": {
        "translation": [{"model": TRANSLATION_MODEL, "languages": None}],
        "transliteration": [{"model": TRANSLITERATION_MODEL, "languages": None}]}, "transliterate_translate": False}]
    assert body["defaults"] == {"translation": None, "transliteration": None, "detection": None}
