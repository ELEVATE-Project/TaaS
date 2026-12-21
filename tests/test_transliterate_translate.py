"""POST /v1/transliterate-translate on the real app with fake providers, a fake glossary, and the real adapters on fake transports."""
from __future__ import annotations

import json
from dataclasses import dataclass, field

import httpx
import pytest
from sqlalchemy.exc import SQLAlchemyError
from starlette.middleware.base import BaseHTTPMiddleware

from tests.conftest import TEST_AUTH, make_settings
from tests.helpers_core import TRANSLATION_MODEL, TRANSLITERATION_MODEL, FakeGlossary, Script
from tests.helpers_detect import ENGLISH_KN, NATIVE_KN, ROMAN_KN, FakeFullProvider, two_step_body, two_steps
from tests.helpers_google import FakeClient
from translation_service.errors import ERROR_AUTH, ERROR_BAD_REQUEST, ERROR_QUOTA, ERROR_SERVICE, ProviderError
from translation_service.glossary.apply import GlossaryResult
from translation_service.main import create_app
from translation_service.providers.base import TwoStepText
from translation_service.providers.bhashini import BhashiniProvider
from translation_service.providers.google import GoogleProvider
from translation_service.providers.registry import ProviderRegistry
from translation_service.schemas import GlossaryAction
from translation_service.tracing import RequestSummary

TOKEN = "synthetic-token"
ROMAN_HI = "mujhe shikshak banna hai"
NO_CHOICE_BODY = {"source_language": "kn", "items": [{"id": "a", "text": ROMAN_KN}]}      # no provider, no models: the defaults decide


@dataclass
class Api:
    client: httpx.AsyncClient
    provider: FakeFullProvider
    glossary: FakeGlossary
    summaries: list[RequestSummary] = field(default_factory=list)

    async def roman(self, **body):
        base = {"provider": "bhashini", "model": TRANSLATION_MODEL, "transliteration_model": TRANSLITERATION_MODEL,
                "source_language": "kn", "items": [{"id": "a", "text": ROMAN_KN}]}
        return await self.client.post("/v1/transliterate-translate", json={**base, **body})

    @property
    def summary(self) -> RequestSummary:
        return self.summaries[-1]


def full_provider(**kwargs) -> FakeFullProvider:
    kwargs.setdefault("translation_models", (TRANSLATION_MODEL,))
    kwargs.setdefault("transliteration_models", (TRANSLITERATION_MODEL,))
    return FakeFullProvider(name="bhashini", **kwargs)


@pytest.fixture
async def make_api(override_auth):
    """`make_api(provider=..., glossary=..., registry=..., **settings)` -> Api. The fake provider is registered as 'bhashini'."""
    opened: list[httpx.AsyncClient] = []

    def build(provider: FakeFullProvider | None = None, glossary: FakeGlossary | None = None, registry: ProviderRegistry | None = None,
              **settings) -> Api:
        provider = provider if provider is not None else full_provider()
        glossary = glossary if glossary is not None else FakeGlossary()
        registry = registry if registry is not None else ProviderRegistry({"bhashini": provider})
        app = create_app(make_settings(**settings), registry=registry, glossary_applier=glossary)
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


def google_registry(bhashini: FakeFullProvider | None = None) -> tuple[ProviderRegistry, FakeClient, dict]:
    """A registry with the fake Bhashini provider and the REAL Google adapter on a fake client, and the settings that allow both."""
    settings = dict(ALLOWED_PROVIDERS="bhashini,google", GOOGLE_PROJECT_ID="proj-1", GOOGLE_APPLICATION_CREDENTIALS=__file__,
                    GOOGLE_TRANSLITERATION_MODELS="g/translit")
    client = FakeClient()
    google = GoogleProvider(make_settings(**settings), client=client)
    return ProviderRegistry({"bhashini": bhashini if bhashini is not None else full_provider(), "google": google}), client, settings


# --- the happy path --------------------------------------------------------------------------------------------------------------

async def test_returns_the_translation_and_the_native_script_spelling_per_item(make_api):
    api = make_api()
    response = await api.roman(items=[{"id": "r-1:4", "text": ROMAN_KN}, {"id": "r-1:6", "text": ROMAN_HI}])
    assert response.status_code == 200
    body = response.json()
    assert body["request_id"].startswith("req_") and body["request_id"] == response.headers["X-Request-ID"]
    assert (body["provider"], body["model"], body["transliteration_model"]) == ("bhashini", TRANSLATION_MODEL, TRANSLITERATION_MODEL)
    assert (body["source_language"], body["target_language"]) == ("kn", "en")
    assert body["results"] == [
        {"id": "r-1:4", "status": "ok", "text": f"EN:{ROMAN_KN}", "transliterated_text": f"NATIVE:{ROMAN_KN}",
         "corrected": False, "glossary": []},
        {"id": "r-1:6", "status": "ok", "text": f"EN:{ROMAN_HI}", "transliterated_text": f"NATIVE:{ROMAN_HI}",
         "corrected": False, "glossary": []}]
    assert body["usage"] == {"items": 2, "chars": len(ROMAN_KN) + len(ROMAN_HI), "failed": 0}
    assert body["glossary"] == {"applied": 0, "flagged": 0}
    assert api.provider.two_step_calls == [([ROMAN_KN, ROMAN_HI], "kn", "en", TRANSLATION_MODEL, TRANSLITERATION_MODEL)]


async def test_the_target_language_defaults_to_english_and_another_target_is_passed_on(make_api):
    api = make_api()
    await api.roman()
    assert api.provider.two_step_calls[-1][1:3] == ("kn", "en")
    response = await api.roman(source_language="hi", target_language="kn")
    assert response.status_code == 200 and api.provider.two_step_calls[-1][1:3] == ("hi", "kn")
    assert (response.json()["source_language"], response.json()["target_language"]) == ("hi", "kn")


async def test_no_endpoint_of_the_plain_tasks_is_touched(make_api):
    api = make_api()
    await api.roman()
    assert api.provider.calls == [] and api.provider.detect_calls == []


# --- provider and model resolution -----------------------------------------------------------------------------------------------

async def test_the_defaults_of_translation_and_transliteration_are_used_when_both_are_set_for_the_same_provider(make_api):
    api = make_api(DEFAULT_TRANSLATION_PROVIDER="bhashini", DEFAULT_TRANSLATION_MODEL=TRANSLATION_MODEL,
                   DEFAULT_TRANSLITERATION_PROVIDER="bhashini", DEFAULT_TRANSLITERATION_MODEL=TRANSLITERATION_MODEL)
    response = await api.client.post("/v1/transliterate-translate", json=NO_CHOICE_BODY)
    assert response.status_code == 200
    body = response.json()
    assert (body["provider"], body["model"], body["transliteration_model"]) == ("bhashini", TRANSLATION_MODEL, TRANSLITERATION_MODEL)
    assert (api.summary.provider, api.summary.model) == ("bhashini", TRANSLATION_MODEL)


async def test_no_provider_and_no_defaults_is_a_422_that_says_so(make_api):
    api = make_api()
    response = await api.client.post("/v1/transliterate-translate", json=NO_CHOICE_BODY)
    assert response.status_code == 422
    assert response.json()["detail"] == ("provider, model and transliteration_model are required "
                                         "(no default is configured for both translation and transliteration)")
    assert api.provider.two_step_calls == [] and api.summary.error_kind == ERROR_BAD_REQUEST


@pytest.mark.parametrize("settings", [
    dict(DEFAULT_TRANSLATION_PROVIDER="bhashini", DEFAULT_TRANSLATION_MODEL=TRANSLATION_MODEL),
    dict(DEFAULT_TRANSLITERATION_PROVIDER="bhashini", DEFAULT_TRANSLITERATION_MODEL=TRANSLITERATION_MODEL),
])
async def test_a_default_for_only_one_of_the_two_tasks_is_refused(make_api, settings):
    api = make_api(**settings)
    response = await api.client.post("/v1/transliterate-translate", json=NO_CHOICE_BODY)
    assert response.status_code == 422 and "no default is configured for both" in response.json()["detail"]
    assert api.provider.two_step_calls == []


async def test_defaults_of_two_different_providers_are_refused_with_a_message_that_says_what_to_do(make_api):
    registry, _, settings = google_registry()
    api = make_api(registry=registry, DEFAULT_TRANSLATION_PROVIDER="bhashini", DEFAULT_TRANSLATION_MODEL=TRANSLATION_MODEL,
                   DEFAULT_TRANSLITERATION_PROVIDER="google", DEFAULT_TRANSLITERATION_MODEL="g/translit", **settings)
    response = await api.client.post("/v1/transliterate-translate", json=NO_CHOICE_BODY)
    assert response.status_code == 422
    assert response.json()["detail"] == ("the default translation and transliteration providers differ: "
                                         "name provider, model and transliteration_model in the request")


async def test_the_request_overrides_the_defaults(make_api):
    api = make_api(provider=full_provider(translation_models=(TRANSLATION_MODEL, "other/model")),
                   DEFAULT_TRANSLATION_PROVIDER="bhashini", DEFAULT_TRANSLATION_MODEL=TRANSLATION_MODEL,
                   DEFAULT_TRANSLITERATION_PROVIDER="bhashini", DEFAULT_TRANSLITERATION_MODEL=TRANSLITERATION_MODEL)
    response = await api.roman(model="other/model")
    assert response.status_code == 200 and response.json()["model"] == "other/model"
    assert api.provider.two_step_calls[0][3:] == ("other/model", TRANSLITERATION_MODEL)


@pytest.mark.parametrize("only", [
    {"provider": "bhashini"},
    {"provider": "bhashini", "model": TRANSLATION_MODEL},
    {"provider": "bhashini", "transliteration_model": TRANSLITERATION_MODEL},
    {"model": TRANSLATION_MODEL, "transliteration_model": TRANSLITERATION_MODEL},
    {"model": TRANSLATION_MODEL},
    {"transliteration_model": TRANSLITERATION_MODEL},
])
async def test_provider_model_and_transliteration_model_come_together_or_not_at_all(make_api, only):
    api = make_api(DEFAULT_TRANSLATION_PROVIDER="bhashini", DEFAULT_TRANSLATION_MODEL=TRANSLATION_MODEL,
                   DEFAULT_TRANSLITERATION_PROVIDER="bhashini", DEFAULT_TRANSLITERATION_MODEL=TRANSLITERATION_MODEL)
    response = await api.client.post("/v1/transliterate-translate", json={**only, "source_language": "kn",
                                                                           "items": [{"id": "a", "text": ROMAN_KN}]})
    assert response.status_code == 422
    assert "must be given together" in json.dumps(response.json())
    assert api.provider.two_step_calls == []


async def test_a_provider_that_is_not_enabled_is_a_422(make_api):
    api = make_api()
    response = await api.roman(provider="other")
    assert response.status_code == 422 and response.json()["detail"] == "provider 'other' is not enabled"
    assert api.provider.two_step_calls == []


async def test_google_cannot_transliterate_and_translate_and_is_refused_before_any_call(make_api):
    registry, client, settings = google_registry()
    api = make_api(registry=registry, **settings)
    response = await api.roman(provider="google", model="general/nmt", transliteration_model="g/translit")
    assert response.status_code == 422
    assert response.json()["detail"] == ("provider 'google' cannot transliterate and translate in one call "
                                         "(it has no transliteration); use bhashini")
    assert client.calls == [] and client.detect_calls == []
    assert api.summary.error_kind == ERROR_BAD_REQUEST and (api.summary.provider, api.summary.model) == ("google", "general/nmt")


async def test_a_model_outside_the_translation_list_and_one_outside_the_transliteration_list_are_422(make_api):
    api = make_api()
    response = await api.roman(model="vendor/other-model")
    assert response.json()["detail"] == "model 'vendor/other-model' is not allowed for translation on bhashini"
    response = await api.roman(transliteration_model="vendor/other-model")
    assert response.json()["detail"] == "model 'vendor/other-model' is not allowed for transliteration on bhashini"
    assert api.provider.two_step_calls == []


async def test_the_two_models_cannot_be_swapped(make_api):
    api = make_api()
    response = await api.roman(model=TRANSLITERATION_MODEL, transliteration_model=TRANSLATION_MODEL)
    assert response.status_code == 422
    assert response.json()["detail"] == f"model '{TRANSLITERATION_MODEL}' is not allowed for translation on bhashini"


async def test_a_detection_model_is_not_a_translation_model(make_api):
    api = make_api(provider=full_provider(detection_models=("d1",)))
    assert (await api.roman(model="d1")).status_code == 422


async def test_a_language_the_transliteration_model_cannot_spell_is_a_422(make_api):
    api = make_api(provider=full_provider(supported=False))
    response = await api.roman()
    assert response.status_code == 422
    assert response.json()["detail"] == (f"language kn is not supported by transliteration model '{TRANSLITERATION_MODEL}' on bhashini "
                                         f"(it must spell English letters in that language's script)")
    assert api.provider.two_step_calls == []


async def test_a_translation_pair_the_model_does_not_have_is_a_422_through_the_real_adapter(override_auth):
    script = Script([(200, two_step_body(["n"], ["e"]))])
    settings = make_settings(BHASHINI_TOKEN=TOKEN)
    provider = BhashiniProvider(settings, transport=script.transport())
    app = override_auth(create_app(settings, registry=ProviderRegistry({"bhashini": provider}), glossary_applier=FakeGlossary()))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post("/v1/transliterate-translate", json={
            "provider": "bhashini", "model": TRANSLATION_MODEL, "transliteration_model": TRANSLITERATION_MODEL, "source_language": "ur",
            "items": [{"id": "a", "text": ROMAN_KN}]})
    assert response.status_code == 422
    assert response.json()["detail"] == (
        f"language pair ur -> en is not supported by model '{TRANSLATION_MODEL}' on bhashini for translation")
    assert script.requests == []
    await provider.aclose()


async def test_too_many_items_is_a_422_and_the_limit_is_inclusive(make_api):
    api = make_api(MAX_ITEMS_PER_REQUEST=2)
    items = [{"id": f"i{n}", "text": ROMAN_KN} for n in range(3)]
    response = await api.roman(items=items)
    assert response.status_code == 422 and response.json()["detail"] == "too many items: 3 (the maximum is 2)"
    assert api.provider.two_step_calls == []
    assert (await api.roman(items=items[:2])).status_code == 200


# --- the schema rejects bad bodies -----------------------------------------------------------------------------------------------

@pytest.mark.parametrize("body, reason", [
    ({"source_language": "en"}, "not 'en'"),
    ({"source_language": "EN"}, "not 'en'"),
    ({"source_language": "en", "target_language": "kn"}, "not 'en'"),
    ({"source_language": "kn", "target_language": "kn"}, "must differ"),
    ({"source_language": "not a code"}, "language code"),
    ({"target_language": ""}, "language code"),
    ({"items": [{"id": "a", "text": ROMAN_KN}, {"id": "a", "text": ROMAN_HI}]}, "unique"),
    ({"items": [{"id": "a", "text": ""}]}, "text must not be empty"),
    ({"items": [{"id": "a", "text": "   "}]}, "text must not be empty"),
    ({"items": [{"id": "", "text": ROMAN_KN}]}, "at least 1 character"),
    ({"items": []}, "at least 1 item"),
    ({"surprise": 1}, "Extra inputs are not permitted"),
    ({"options": {"glossary": "maybe"}}, "'off', 'flag' or 'replace'"),
    ({"options": {"surprise": True}}, "Extra inputs are not permitted"),
    ({"transliteration_model": ""}, "at least 1 character"),
    ({"transliteration_model": "bad name!"}, "not allowed for transliteration"),
    ({"trace": {"caller_trace_id": "bad\x01id"}}, "printable ASCII"),
])
async def test_the_schema_rejects_bad_bodies_before_any_call(make_api, body, reason):
    api = make_api()
    response = await api.roman(**body)
    assert response.status_code == 422
    assert len(reason) > 0                       # an empty reason would make the next line pass for every answer
    assert reason in json.dumps(response.json())
    assert api.provider.two_step_calls == []


async def test_a_body_without_a_source_language_is_a_422(make_api):
    api = make_api()
    response = await api.client.post("/v1/transliterate-translate", json={
        "provider": "bhashini", "model": TRANSLATION_MODEL, "transliteration_model": TRANSLITERATION_MODEL,
        "items": [{"id": "a", "text": ROMAN_KN}]})
    assert response.status_code == 422


# --- partial failure -------------------------------------------------------------------------------------------------------------

async def test_a_failed_item_is_returned_with_a_200_counted_and_has_neither_text(make_api):
    api = make_api(MAX_TEXT_CHARS=10)
    long_text = "y" * 11
    response = await api.roman(items=[{"id": "ok", "text": "short"}, {"id": "long", "text": long_text}])
    assert response.status_code == 200
    body = response.json()
    assert body["results"][0]["status"] == "ok" and body["results"][0]["transliterated_text"] == "NATIVE:short"
    assert body["results"][1] == {"id": "long", "status": "failed", "corrected": False, "glossary": [],
                                  "error": {"kind": "bad_request", "message": "text is longer than 10 characters"}}
    assert body["usage"] == {"items": 2, "chars": 5 + 11, "failed": 1}
    assert long_text not in response.text
    assert api.summary.failed_items == 1


async def test_an_item_with_an_empty_spelling_or_translation_is_failed_alone(make_api):
    def handler(texts):
        return [TwoStepText("", "e") if text == "x1" else TwoStepText("n", "") if text == "x2" else TwoStepText("n", "e") for text in texts]

    api = make_api(provider=full_provider(two_step_handler=handler))
    response = await api.roman(items=[{"id": "a", "text": "x1"}, {"id": "b", "text": "x2"}, {"id": "c", "text": "x3"}])
    assert [r["status"] for r in response.json()["results"]] == ["failed", "failed", "ok"]
    assert response.json()["results"][0]["error"] == {"kind": "service", "message": "provider returned an empty text"}
    assert "transliterated_text" not in response.json()["results"][0]
    assert api.summary.failed_items == 2


async def test_a_bad_text_in_a_batch_is_isolated_by_the_core(make_api):
    def handler(texts):
        if "bad" in texts:
            raise ProviderError("HTTP 422", ERROR_BAD_REQUEST)
        return two_steps(texts)

    api = make_api(provider=full_provider(two_step_handler=handler))
    response = await api.roman(items=[{"id": "a", "text": "fine"}, {"id": "b", "text": "bad"}])
    assert response.status_code == 200
    assert [r["status"] for r in response.json()["results"]] == ["ok", "failed"]
    assert response.json()["results"][1]["error"] == {"kind": "bad_request", "message": "HTTP 422"}


# --- provider failures of the whole request --------------------------------------------------------------------------------------

@pytest.mark.parametrize("kind, status", [(ERROR_SERVICE, 502), (ERROR_AUTH, 502), (ERROR_QUOTA, 503)])
async def test_a_provider_outage_is_a_502_or_a_503_and_sets_the_error_kind(make_api, kind, status):
    def handler(texts):
        raise ProviderError("HTTP 599 (gave up after 4 attempt(s))", kind)

    api = make_api(provider=full_provider(two_step_handler=handler))
    response = await api.roman(items=[{"id": "a", "text": ROMAN_KN}, {"id": "b", "text": ROMAN_HI}])
    assert response.status_code == status
    assert response.json() == {"detail": "provider 'bhashini' is unavailable: HTTP 599 (gave up after 4 attempt(s))"}
    assert api.summary.error_kind == kind and api.summary.failed_items == 2


async def test_a_request_where_every_call_timed_out_is_a_502_and_the_glossary_is_not_called(make_api):
    api = make_api(provider=full_provider(delay=5.0), REQUEST_TIMEOUT_SECONDS=0.1, BHASHINI_TIMEOUT_SECONDS=0.1, GOOGLE_TIMEOUT_SECONDS=0.1)
    response = await api.roman(options={"glossary": "replace"})
    assert response.status_code == 502
    assert response.json() == {"detail": "provider 'bhashini' is unavailable: request timeout"}
    assert api.glossary.calls == []


# --- glossary --------------------------------------------------------------------------------------------------------------------

def replaced(item_id: str, text: str) -> GlossaryResult:
    action = GlossaryAction(entry_id="e1", term="teacher", action="replaced", from_text="instructor", to_text="teacher")
    return GlossaryResult(id=item_id, text=text, status="ok", corrected=True, actions=[action])


def flagged(item_id: str, text: str) -> GlossaryResult:
    return GlossaryResult(id=item_id, text=text, status="needs_review", corrected=False,
                          actions=[GlossaryAction(entry_id="e1", term="teacher", action="flagged")])


async def test_glossary_off_never_calls_the_applier(make_api):
    api = make_api()
    assert (await api.roman(options={"glossary": "off"})).status_code == 200
    assert (await api.roman()).status_code == 200
    assert api.glossary.calls == []


@pytest.mark.parametrize("mode", ["flag", "replace"])
async def test_the_glossary_is_matched_against_the_native_script_text_not_the_latin_letters(make_api, mode):
    api = make_api(provider=full_provider(two_step_handler=lambda texts: [TwoStepText(f"{NATIVE_KN} #{n}", f"{ENGLISH_KN} #{n}")
                                                                          for n, _ in enumerate(texts)]))
    await api.roman(items=[{"id": "a", "text": ROMAN_KN}, {"id": "b", "text": ROMAN_HI}], options={"glossary": mode})
    (call,) = api.glossary.calls
    assert (call["tenant_id"], call["mode"], call["source_language"]) == ("test-tenant", mode, "kn")
    assert [(i.id, i.source_text, i.output_text) for i in call["items"]] == [
        ("a", f"{NATIVE_KN} #0", f"{ENGLISH_KN} #0"), ("b", f"{NATIVE_KN} #1", f"{ENGLISH_KN} #1")]
    assert all(ROMAN_KN not in i.source_text and ROMAN_HI not in i.source_text for i in call["items"])


async def test_replace_merges_the_corrected_text_and_keeps_the_spelling(make_api):
    api = make_api(glossary=FakeGlossary({"a": replaced("a", "I want to be a teacher.")}, version="2026-12-15T10:00:00Z"))
    response = await api.roman(items=[{"id": "a", "text": ROMAN_KN}, {"id": "b", "text": ROMAN_HI}], options={"glossary": "replace"})
    first, second = response.json()["results"]
    assert first["text"] == "I want to be a teacher." and first["corrected"] is True and first["status"] == "ok"
    assert first["transliterated_text"] == f"NATIVE:{ROMAN_KN}"
    assert first["glossary"] == [{"entry_id": "e1", "term": "teacher", "action": "replaced", "from": "instructor", "to": "teacher"}]
    assert second["text"] == f"EN:{ROMAN_HI}" and second["corrected"] is False and second["transliterated_text"] == f"NATIVE:{ROMAN_HI}"
    assert response.json()["glossary"] == {"version": "2026-12-15T10:00:00Z", "applied": 1, "flagged": 0}


async def test_flag_marks_the_item_for_review_and_counts_it(make_api):
    api = make_api(glossary=FakeGlossary({"b": flagged("b", f"EN:{ROMAN_HI}")}))
    response = await api.roman(items=[{"id": "a", "text": ROMAN_KN}, {"id": "b", "text": ROMAN_HI}], options={"glossary": "flag"})
    body = response.json()
    assert [r["status"] for r in body["results"]] == ["ok", "needs_review"]
    assert body["results"][1]["transliterated_text"] == f"NATIVE:{ROMAN_HI}"
    assert body["glossary"] == {"version": "v-test", "applied": 0, "flagged": 1}


async def test_failed_items_are_not_sent_to_the_glossary(make_api):
    api = make_api(MAX_TEXT_CHARS=10, glossary=FakeGlossary({"ok": replaced("ok", "teacher")}))
    response = await api.roman(items=[{"id": "ok", "text": "short"}, {"id": "long", "text": "y" * 11}], options={"glossary": "replace"})
    (call,) = api.glossary.calls
    assert [i.id for i in call["items"]] == ["ok"]
    assert response.json()["results"][1]["status"] == "failed"


async def test_the_glossary_is_not_called_when_nothing_translated(make_api):
    api = make_api(MAX_TEXT_CHARS=5)
    response = await api.roman(items=[{"id": "long", "text": "y" * 6}], options={"glossary": "replace"})
    assert response.status_code == 200 and api.glossary.calls == []


@pytest.mark.parametrize("mode", ["flag", "replace"])
async def test_the_glossary_needs_english_output_and_is_refused_before_any_call(make_api, mode):
    api = make_api()
    response = await api.roman(target_language="hi", options={"glossary": mode})
    assert response.status_code == 422
    assert response.json()["detail"] == "options.glossary applies only when target_language is 'en'"
    assert api.provider.two_step_calls == [] and api.glossary.calls == []
    assert api.summary.error_kind == ERROR_BAD_REQUEST


async def test_another_target_language_without_the_glossary_is_fine(make_api):
    api = make_api()
    assert (await api.roman(target_language="hi", options={"glossary": "off"})).status_code == 200
    assert (await api.roman(target_language="hi")).status_code == 200


@pytest.mark.parametrize("failure", [ConnectionRefusedError("down"), TimeoutError("slow"), SQLAlchemyError("db")])
async def test_an_unreachable_glossary_database_is_a_503_with_the_specific_message(make_api, failure):
    api = make_api(glossary=FakeGlossary(raises=failure))
    response = await api.roman(options={"glossary": "replace"})
    assert response.status_code == 503
    assert response.json() == {"detail": "The glossary is unavailable; retry, or send the request with options.glossary 'off'."}


# --- request summary -------------------------------------------------------------------------------------------------------------

async def test_the_request_summary_is_filled_without_texts(make_api):
    api = make_api()
    await api.roman(items=[{"id": "a", "text": ROMAN_KN}, {"id": "b", "text": ROMAN_HI}], trace={"caller_trace_id": "abc-123"})
    summary = api.summary
    assert (summary.provider, summary.model) == ("bhashini", TRANSLATION_MODEL)
    assert (summary.source_language, summary.target_language) == ("kn", "en")
    assert summary.items == 2 and summary.chars == len(ROMAN_KN) + len(ROMAN_HI) and summary.failed_items == 0
    assert summary.caller_trace_id == "abc-123" and summary.error_kind is None
    assert (summary.tenant_id, summary.service_id) == (TEST_AUTH.tenant_id, str(TEST_AUTH.service_id))
    assert summary.endpoint == "POST /v1/transliterate-translate"
    assert ROMAN_KN not in repr(summary)


async def test_a_rejected_request_still_records_what_was_asked(make_api):
    api = make_api()
    await api.roman(provider="other", trace={"caller_trace_id": "t-9"})
    summary = api.summary
    assert (summary.provider, summary.items, summary.caller_trace_id) == ("other", 1, "t-9")
    assert (summary.source_language, summary.target_language) == ("kn", "en") and summary.error_kind == ERROR_BAD_REQUEST


async def test_the_caller_trace_id_of_the_body_is_on_the_log_lines_of_the_request(make_api, capsys):
    def handler(texts):
        if len(texts) > 1:
            raise ProviderError("HTTP 400", ERROR_BAD_REQUEST)
        return two_steps(texts)

    api = make_api(provider=full_provider(two_step_handler=handler))
    capsys.readouterr()
    await api.roman(items=[{"id": "a", "text": ROMAN_KN}, {"id": "b", "text": ROMAN_HI}], trace={"caller_trace_id": "body-trace-1"})
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.startswith("{")]
    warnings = [line for line in lines if line["event"] == "batch_rejected_retrying_one_by_one"]
    assert len(warnings) == 1 and warnings[0]["caller_trace_id"] == "body-trace-1"


# --- the real Bhashini adapter on a fake transport -------------------------------------------------------------------------------

async def test_through_the_real_bhashini_adapter(override_auth):
    script = Script([(200, two_step_body([[NATIVE_KN, "other candidate"]], [ENGLISH_KN]))])
    settings = make_settings(BHASHINI_TOKEN=TOKEN)
    provider = BhashiniProvider(settings, transport=script.transport())
    app = override_auth(create_app(settings, registry=ProviderRegistry({"bhashini": provider}), glossary_applier=FakeGlossary()))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post("/v1/transliterate-translate", json={
            "provider": "bhashini", "model": TRANSLATION_MODEL, "transliteration_model": TRANSLITERATION_MODEL, "source_language": "kn",
            "items": [{"id": "a", "text": ROMAN_KN}]})
    assert response.status_code == 200
    assert response.json()["results"] == [{"id": "a", "status": "ok", "text": ENGLISH_KN, "transliterated_text": NATIVE_KN,
                                           "corrected": False, "glossary": []}]
    (payload, headers), = script.requests
    assert [task["taskType"] for task in payload["pipelineTasks"]] == ["transliteration", "translation"]
    assert payload["inputData"] == {"input": [{"source": ROMAN_KN}]} and headers["Authorization"] == TOKEN
    assert TOKEN not in response.text
    await provider.aclose()


async def test_a_rejected_token_through_the_real_adapter_is_a_502_without_the_token_or_texts(override_auth):
    script = Script([(401, f"bad token {TOKEN} {ROMAN_KN}".encode())])
    settings = make_settings(BHASHINI_TOKEN=TOKEN)
    provider = BhashiniProvider(settings, transport=script.transport())
    app = override_auth(create_app(settings, registry=ProviderRegistry({"bhashini": provider}), glossary_applier=FakeGlossary()))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post("/v1/transliterate-translate", json={
            "provider": "bhashini", "model": TRANSLATION_MODEL, "transliteration_model": TRANSLITERATION_MODEL, "source_language": "kn",
            "items": [{"id": "a", "text": ROMAN_KN}]})
    assert response.status_code == 502 and response.json() == {"detail": "provider 'bhashini' is unavailable: HTTP 401"}
    assert TOKEN not in response.text and ROMAN_KN not in response.text
    await provider.aclose()


# --- GET /v1/providers -----------------------------------------------------------------------------------------------------------

async def test_providers_says_which_provider_can_serve_the_endpoint(make_api):
    registry, _, settings = google_registry()
    api = make_api(registry=registry, **settings)
    body = (await api.client.get("/v1/providers")).json()
    flags = {entry["name"]: entry["transliterate_translate"] for entry in body["providers"]}
    assert flags == {"bhashini": True, "google": False}
