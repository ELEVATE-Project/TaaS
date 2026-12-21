"""POST /v1/detect-language on the real app with fake providers and with the real adapters on fake transports. Texts are made up."""
from __future__ import annotations

import json
from dataclasses import dataclass, field

import httpx
import pytest
from starlette.middleware.base import BaseHTTPMiddleware

from tests.conftest import TEST_AUTH, make_settings
from tests.helpers_core import KN, TRANSLATION_MODEL, FakeProvider, Script
from tests.helpers_detect import (
    DETECTION_MODEL,
    NATIVE_KN,
    ROMAN_KN,
    TLD_MODEL,
    DetectOnlyProvider,
    FakeFullProvider,
    detection_body,
    guess,
    kannada_guess,
)
from tests.helpers_google import FakeClient
from translation_service.errors import ERROR_AUTH, ERROR_BAD_REQUEST, ERROR_QUOTA, ERROR_SERVICE, ProviderError
from translation_service.main import create_app
from translation_service.providers.base import Prediction
from translation_service.providers.bhashini import BhashiniProvider
from translation_service.providers.google import GoogleProvider
from translation_service.providers.registry import ProviderRegistry
from translation_service.tracing import RequestSummary

TOKEN = "synthetic-token"


@dataclass
class Api:
    client: httpx.AsyncClient
    provider: FakeFullProvider
    summaries: list[RequestSummary] = field(default_factory=list)

    async def detect(self, **body):
        base = {"provider": "bhashini", "model": DETECTION_MODEL, "items": [{"id": "a", "text": ROMAN_KN}]}
        return await self.client.post("/v1/detect-language", json={**base, **body})

    @property
    def summary(self) -> RequestSummary:
        return self.summaries[-1]


@pytest.fixture
async def make_api(override_auth):
    """`make_api(provider=..., registry=..., **settings)` -> Api. The fake provider is 'bhashini' unless a registry is given."""
    opened: list[httpx.AsyncClient] = []

    def build(provider: FakeFullProvider | None = None, registry: ProviderRegistry | None = None, **settings) -> Api:
        provider = provider if provider is not None else FakeFullProvider(
            name="bhashini", translation_models=(TRANSLATION_MODEL,), detection_models=(DETECTION_MODEL, TLD_MODEL))
        registry = registry if registry is not None else ProviderRegistry({"bhashini": provider})
        app = create_app(make_settings(**settings), registry=registry)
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
        return Api(client, provider, summaries)

    yield build
    for client in opened:
        await client.aclose()


# --- the happy path ---------------------------------------------------------------------------------------------------------------

async def test_detect_returns_the_guesses_per_item_with_usage(make_api):
    api = make_api()
    response = await api.detect(top_k=2, items=[{"id": "sub-1:4", "text": NATIVE_KN}, {"id": "sub-1:6", "text": ROMAN_KN}])
    assert response.status_code == 200
    body = response.json()
    assert body["request_id"].startswith("req_") and body["request_id"] == response.headers["X-Request-ID"]
    assert (body["provider"], body["model"]) == ("bhashini", DETECTION_MODEL)
    guesses = [{"language": "kn", "script": "Knda", "confidence": 0.9}, {"language": "hi", "script": "Deva", "confidence": 0.05}]
    assert body["results"] == [{"id": "sub-1:4", "status": "ok", "predictions": guesses},
                               {"id": "sub-1:6", "status": "ok", "predictions": guesses}]
    assert body["usage"] == {"items": 2, "chars": len(NATIVE_KN) + len(ROMAN_KN), "failed": 0}
    assert set(body) == {"request_id", "provider", "model", "results", "usage"}
    assert api.provider.detect_calls == [([NATIVE_KN, ROMAN_KN], DETECTION_MODEL, 2)]


async def test_top_k_defaults_to_one_and_is_cut_in_the_answer(make_api):
    api = make_api()
    body = (await api.detect()).json()
    assert [guess["language"] for guess in body["results"][0]["predictions"]] == ["kn"]
    assert api.provider.detect_calls[0][2] == 1


@pytest.mark.parametrize("top_k", [1, 5])
async def test_the_limits_of_top_k_are_accepted(make_api, top_k):
    api = make_api()
    assert (await api.detect(top_k=top_k)).status_code == 200
    assert api.provider.detect_calls[0][2] == top_k


async def test_a_script_the_provider_does_not_know_is_left_out_of_the_answer(make_api):
    provider = FakeFullProvider(name="bhashini", detection_models=(DETECTION_MODEL,),
                                detect_handler=lambda texts, model, top_k: [[Prediction("kn", None, 0.5)] for _ in texts])
    body = (await make_api(provider=provider).detect()).json()
    assert body["results"][0]["predictions"] == [{"language": "kn", "confidence": 0.5}]


async def test_the_answer_does_not_echo_the_texts(make_api):
    response = await make_api().detect()
    assert ROMAN_KN not in response.text


# --- provider and model resolution -------------------------------------------------------------------------------------------------

async def test_the_detection_default_is_used_when_the_request_names_no_provider(make_api):
    api = make_api(DEFAULT_DETECTION_PROVIDER="bhashini", DEFAULT_DETECTION_MODEL=TLD_MODEL)
    response = await api.client.post("/v1/detect-language", json={"items": [{"id": "a", "text": ROMAN_KN}]})
    assert response.status_code == 200
    assert (response.json()["provider"], response.json()["model"]) == ("bhashini", TLD_MODEL)
    assert (api.summary.provider, api.summary.model) == ("bhashini", TLD_MODEL)
    assert api.provider.detect_calls[0][1] == TLD_MODEL


async def test_the_translation_default_is_not_a_detection_default(make_api):
    api = make_api(DEFAULT_TRANSLATION_PROVIDER="bhashini", DEFAULT_TRANSLATION_MODEL=TRANSLATION_MODEL)
    response = await api.client.post("/v1/detect-language", json={"items": [{"id": "a", "text": ROMAN_KN}]})
    assert response.status_code == 422
    assert response.json()["detail"] == "provider and model are required (no default is configured for detection)"


async def test_no_provider_and_no_default_is_a_422_that_says_so(make_api):
    api = make_api()
    response = await api.client.post("/v1/detect-language", json={"items": [{"id": "a", "text": ROMAN_KN}]})
    assert response.status_code == 422
    assert response.json()["detail"] == "provider and model are required (no default is configured for detection)"
    assert api.provider.detect_calls == [] and api.summary.error_kind == ERROR_BAD_REQUEST


async def test_the_request_overrides_the_default(make_api):
    api = make_api(DEFAULT_DETECTION_PROVIDER="bhashini", DEFAULT_DETECTION_MODEL=DETECTION_MODEL)
    response = await api.detect(model=TLD_MODEL)
    assert response.json()["model"] == TLD_MODEL


@pytest.mark.parametrize("only", [{"provider": "bhashini"}, {"model": DETECTION_MODEL}])
async def test_provider_without_model_and_model_without_provider_are_rejected_by_the_schema(make_api, only):
    api = make_api(DEFAULT_DETECTION_PROVIDER="bhashini", DEFAULT_DETECTION_MODEL=DETECTION_MODEL)
    response = await api.client.post("/v1/detect-language", json={**only, "items": [{"id": "a", "text": ROMAN_KN}]})
    assert response.status_code == 422 and "provider and model must be given together" in json.dumps(response.json())
    assert api.provider.detect_calls == []


async def test_a_provider_that_is_not_enabled_is_a_422(make_api):
    api = make_api()
    response = await api.detect(provider="google", model="language-detection/default")
    assert response.status_code == 422 and response.json()["detail"] == "provider 'google' is not enabled"
    assert api.provider.detect_calls == []


async def test_a_model_outside_the_detection_list_is_a_422(make_api):
    api = make_api()
    response = await api.detect(model="vendor/other-model")
    assert response.status_code == 422
    assert response.json()["detail"] == "model 'vendor/other-model' is not allowed for detection on bhashini"
    response = await api.detect(model=TRANSLATION_MODEL)               # a translation model is not a detection model
    assert response.status_code == 422 and "is not allowed for detection" in response.json()["detail"]
    assert api.provider.detect_calls == []


async def test_a_provider_without_detection_is_a_422_that_says_so(make_api):
    plain = FakeProvider(name="plain")
    registry = ProviderRegistry({"plain": plain, "bhashini": FakeFullProvider(name="bhashini", detection_models=(DETECTION_MODEL,))})
    api = make_api(registry=registry)
    response = await api.detect(provider="plain", model="m1")
    assert response.status_code == 422 and response.json()["detail"] == "provider 'plain' does not offer language detection"
    assert plain.calls == []


async def test_a_detector_with_an_empty_model_list_is_a_422(make_api):
    registry = ProviderRegistry({"bhashini": FakeFullProvider(name="bhashini", detection_models=())})
    response = await make_api(registry=registry).detect()
    assert response.status_code == 422 and response.json()["detail"] == "provider 'bhashini' does not offer language detection"


async def test_a_provider_with_detection_only_works_for_detection(make_api):
    registry = ProviderRegistry({"bhashini": DetectOnlyProvider(name="bhashini")})
    response = await make_api(registry=registry).detect(model="d1")
    assert response.status_code == 200 and response.json()["results"][0]["predictions"][0]["language"] == "kn"


async def test_too_many_items_is_a_422_and_the_limit_is_inclusive(make_api):
    api = make_api(MAX_ITEMS_PER_REQUEST=2)
    items = [{"id": f"i{n}", "text": KN} for n in range(3)]
    response = await api.detect(items=items)
    assert response.status_code == 422 and response.json()["detail"] == "too many items: 3 (the maximum is 2)"
    assert api.provider.detect_calls == []
    assert (await api.detect(items=items[:2])).status_code == 200


# --- the schema rejects bad bodies ---------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("body", [
    {"top_k": 0}, {"top_k": 6}, {"top_k": -1}, {"top_k": 1.5}, {"top_k": "many"}, {"top_k": None},
    {"items": [{"id": "a", "text": KN}, {"id": "a", "text": ROMAN_KN}]},
    {"items": [{"id": "a", "text": ""}]}, {"items": [{"id": "a", "text": "   "}]}, {"items": [{"id": "", "text": KN}]}, {"items": []},
    {"items": [{"id": "a", "text": "bad\x00text"}]},
    {"surprise": 1}, {"source_language": "kn"}, {"trace": {"caller_trace_id": "bad\x01id"}}, {"trace": {"caller_trace_id": "  "}},
    {"provider": "bad name!", "model": DETECTION_MODEL},
])
async def test_the_schema_rejects_bad_bodies_before_any_call(make_api, body):
    api = make_api()
    response = await api.detect(**body)
    assert response.status_code == 422
    assert api.provider.detect_calls == []


async def test_the_body_must_have_items(make_api):
    api = make_api()
    response = await api.client.post("/v1/detect-language", json={"provider": "bhashini", "model": DETECTION_MODEL})
    assert response.status_code == 422


async def test_the_422_for_duplicate_ids_says_why(make_api):
    response = await make_api().detect(items=[{"id": "a", "text": KN}, {"id": "a", "text": ROMAN_KN}])
    assert "item ids must be unique" in json.dumps(response.json())


# --- partial failure ------------------------------------------------------------------------------------------------------------------

async def test_a_failed_item_is_returned_with_a_200_counted_and_has_no_predictions(make_api):
    api = make_api(MAX_TEXT_CHARS=10)
    long_text = "y" * 11
    response = await api.detect(items=[{"id": "ok", "text": KN}, {"id": "long", "text": long_text}])
    assert response.status_code == 200
    body = response.json()
    assert body["results"][0]["status"] == "ok"
    assert body["results"][1] == {"id": "long", "status": "failed",
                                  "error": {"kind": "bad_request", "message": "text is longer than 10 characters"}}
    assert body["usage"] == {"items": 2, "chars": len(KN) + 11, "failed": 1}
    assert long_text not in response.text
    assert api.summary.failed_items == 1


async def test_an_item_without_any_guess_is_failed_and_the_others_are_not_touched(make_api):
    def handler(texts, model, top_k):
        return [[] if text == "none" else kannada_guess([text], model, top_k)[0] for text in texts]

    api = make_api(provider=FakeFullProvider(name="bhashini", detection_models=(DETECTION_MODEL,), detect_handler=handler))
    response = await api.detect(items=[{"id": "a", "text": "fine"}, {"id": "b", "text": "none"}])
    assert response.status_code == 200
    assert [r["status"] for r in response.json()["results"]] == ["ok", "failed"]
    assert response.json()["results"][1]["error"] == {"kind": "service", "message": "provider returned no language for this text"}
    assert api.summary.failed_items == 1


async def test_a_bad_text_in_a_batch_is_isolated_by_the_core(make_api):
    def handler(texts, model, top_k):
        if "bad" in texts:
            raise ProviderError("HTTP 422", ERROR_BAD_REQUEST)
        return kannada_guess(texts, model, top_k)

    api = make_api(provider=FakeFullProvider(name="bhashini", detection_models=(DETECTION_MODEL,), detect_handler=handler))
    response = await api.detect(items=[{"id": "a", "text": "fine"}, {"id": "b", "text": "bad"}])
    assert response.status_code == 200
    assert [r["status"] for r in response.json()["results"]] == ["ok", "failed"]
    assert response.json()["results"][1]["error"] == {"kind": "bad_request", "message": "HTTP 422"}


# --- provider failures of the whole request ------------------------------------------------------------------------------------------

@pytest.mark.parametrize("kind, status", [(ERROR_SERVICE, 502), (ERROR_AUTH, 502), (ERROR_QUOTA, 503)])
async def test_a_provider_outage_is_a_502_or_a_503_and_sets_the_error_kind(make_api, kind, status):
    def handler(texts, model, top_k):
        raise ProviderError("HTTP 599 (gave up after 4 attempt(s))", kind)

    api = make_api(provider=FakeFullProvider(name="bhashini", detection_models=(DETECTION_MODEL,), detect_handler=handler))
    response = await api.detect(items=[{"id": "a", "text": KN}, {"id": "b", "text": ROMAN_KN}])
    assert response.status_code == status
    assert response.json() == {"detail": "provider 'bhashini' is unavailable: HTTP 599 (gave up after 4 attempt(s))"}
    assert api.summary.error_kind == kind and api.summary.failed_items == 2


async def test_a_request_where_every_call_timed_out_is_a_502(make_api):
    api = make_api(provider=FakeFullProvider(name="bhashini", detection_models=(DETECTION_MODEL,), delay=5.0),
                   REQUEST_TIMEOUT_SECONDS=0.1, BHASHINI_TIMEOUT_SECONDS=0.1, GOOGLE_TIMEOUT_SECONDS=0.1)
    response = await api.detect()
    assert response.status_code == 502
    assert response.json() == {"detail": "provider 'bhashini' is unavailable: request timeout"}


async def test_an_unexpected_detector_exception_is_not_returned(make_api):
    def handler(texts, model, top_k):
        raise RuntimeError(f"cannot detect {texts[0]}")

    api = make_api(provider=FakeFullProvider(name="bhashini", detection_models=(DETECTION_MODEL,), detect_handler=handler))
    response = await api.detect()
    assert response.status_code == 502 and ROMAN_KN not in response.text


# --- request summary ------------------------------------------------------------------------------------------------------------------

async def test_the_request_summary_is_filled_without_texts(make_api):
    api = make_api()
    await api.detect(items=[{"id": "a", "text": KN}, {"id": "b", "text": ROMAN_KN}], trace={"caller_trace_id": "abc-123"})
    summary = api.summary
    assert (summary.provider, summary.model) == ("bhashini", DETECTION_MODEL)
    assert summary.items == 2 and summary.chars == len(KN) + len(ROMAN_KN) and summary.failed_items == 0
    assert summary.caller_trace_id == "abc-123" and summary.error_kind is None
    assert (summary.source_language, summary.target_language) == (None, None)
    assert (summary.tenant_id, summary.service_id) == (TEST_AUTH.tenant_id, str(TEST_AUTH.service_id))
    assert summary.endpoint == "POST /v1/detect-language"
    assert KN not in repr(summary) and ROMAN_KN not in repr(summary)


async def test_a_rejected_request_still_records_what_was_asked(make_api):
    api = make_api()
    await api.detect(provider="google", model="language-detection/default", trace={"caller_trace_id": "t-9"})
    summary = api.summary
    assert (summary.provider, summary.model, summary.items, summary.caller_trace_id) == ("google", "language-detection/default", 1, "t-9")
    assert summary.error_kind == ERROR_BAD_REQUEST


async def test_the_caller_trace_id_of_the_body_is_on_the_log_lines_of_the_request(make_api, capsys):
    def handler(texts, model, top_k):
        if len(texts) > 1:
            raise ProviderError("HTTP 400", ERROR_BAD_REQUEST)       # makes the core log a warning during the request
        return kannada_guess(texts, model, top_k)

    api = make_api(provider=FakeFullProvider(name="bhashini", detection_models=(DETECTION_MODEL,), detect_handler=handler))
    capsys.readouterr()
    await api.detect(items=[{"id": "a", "text": KN}, {"id": "b", "text": ROMAN_KN}], trace={"caller_trace_id": "body-trace-1"})
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.startswith("{")]
    warnings = [line for line in lines if line["event"] == "batch_rejected_retrying_one_by_one"]
    assert len(warnings) == 1 and warnings[0]["caller_trace_id"] == "body-trace-1"


# --- the real adapters on fake transports ----------------------------------------------------------------------------------------------

async def test_through_the_real_bhashini_adapter(override_auth):
    script = Script([(200, detection_body([[guess("kn", 1.00005, "Knda")], [guess("hi", 0.4, None), guess("kn", 0.6, None)]]))])
    settings = make_settings(BHASHINI_TOKEN=TOKEN)
    provider = BhashiniProvider(settings, transport=script.transport())
    app = override_auth(create_app(settings, registry=ProviderRegistry({"bhashini": provider})))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post("/v1/detect-language", json={
            "provider": "bhashini", "model": DETECTION_MODEL, "top_k": 2,
            "items": [{"id": "a", "text": NATIVE_KN}, {"id": "b", "text": ROMAN_KN}]})
    assert response.status_code == 200
    assert response.json()["results"] == [
        {"id": "a", "status": "ok", "predictions": [{"language": "kn", "script": "Knda", "confidence": 1.0}]},
        {"id": "b", "status": "ok", "predictions": [{"language": "kn", "script": "Latn", "confidence": 0.6},
                                                    {"language": "hi", "script": "Latn", "confidence": 0.4}]}]
    assert script.requests[0][0]["pipelineTasks"] == [{"taskType": "txt-lang-detection", "config": {"serviceId": DETECTION_MODEL}}]
    assert TOKEN not in response.text
    await provider.aclose()


async def test_through_the_real_bhashini_adapter_the_percent_model_is_read_as_percent(override_auth):
    script = Script([(200, detection_body([[guess("kn", 87.5, "Knda")]]))])
    settings = make_settings(BHASHINI_TOKEN=TOKEN)
    provider = BhashiniProvider(settings, transport=script.transport())
    app = override_auth(create_app(settings, registry=ProviderRegistry({"bhashini": provider})))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post("/v1/detect-language", json={
            "provider": "bhashini", "model": TLD_MODEL, "items": [{"id": "a", "text": NATIVE_KN}]})
    assert response.json()["results"][0]["predictions"] == [{"language": "kn", "script": "Knda", "confidence": 0.875}]
    await provider.aclose()


async def test_a_rejected_token_through_the_real_adapter_is_a_502_without_the_token_or_texts(override_auth):
    script = Script([(401, f"bad token {TOKEN} {ROMAN_KN}".encode())])
    settings = make_settings(BHASHINI_TOKEN=TOKEN)
    provider = BhashiniProvider(settings, transport=script.transport())
    app = override_auth(create_app(settings, registry=ProviderRegistry({"bhashini": provider})))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post("/v1/detect-language", json={
            "provider": "bhashini", "model": DETECTION_MODEL, "items": [{"id": "a", "text": ROMAN_KN}]})
    assert response.status_code == 502 and response.json() == {"detail": "provider 'bhashini' is unavailable: HTTP 401"}
    assert TOKEN not in response.text and ROMAN_KN not in response.text
    await provider.aclose()


async def test_through_the_real_google_adapter(override_auth):
    client_fake = FakeClient()
    client_fake.detect_script = [[("mni-Mtei", 0.7), ("bn", 0.2)], [("kn", 0.95)]]
    settings = make_settings(ALLOWED_PROVIDERS="google", BHASHINI_TOKEN="", GOOGLE_PROJECT_ID="proj-1",
                             GOOGLE_APPLICATION_CREDENTIALS=__file__)
    provider = GoogleProvider(settings, client=client_fake)
    app = override_auth(create_app(settings, registry=ProviderRegistry({"google": provider})))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post("/v1/detect-language", json={
            "provider": "google", "model": "language-detection/default", "top_k": 2,
            "items": [{"id": "a", "text": "ꯑꯩ ꯃꯤꯇꯩ"}, {"id": "b", "text": NATIVE_KN}]})
    assert response.status_code == 200
    assert response.json()["results"] == [
        {"id": "a", "status": "ok", "predictions": [{"language": "mni", "script": "Mtei", "confidence": 0.7},
                                                    {"language": "bn", "script": "Mtei", "confidence": 0.2}]},
        {"id": "b", "status": "ok", "predictions": [{"language": "kn", "script": "Knda", "confidence": 0.95}]}]
    assert [call["content"] for call in client_fake.detect_calls] == ["ꯑꯩ ꯃꯤꯇꯩ", NATIVE_KN]      # one call per text
    assert response.json()["provider"] == "google"


async def test_a_google_quota_failure_is_a_503(override_auth):
    from google.api_core import exceptions as gexc
    client_fake = FakeClient()
    client_fake.detect_script = [gexc.ResourceExhausted("m")]
    settings = make_settings(ALLOWED_PROVIDERS="google", BHASHINI_TOKEN="", GOOGLE_PROJECT_ID="proj-1",
                             GOOGLE_APPLICATION_CREDENTIALS=__file__, GOOGLE_MAX_RETRIES=0)
    provider = GoogleProvider(settings, client=client_fake)
    app = override_auth(create_app(settings, registry=ProviderRegistry({"google": provider})))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post("/v1/detect-language", json={
            "provider": "google", "model": "language-detection/default", "items": [{"id": "a", "text": ROMAN_KN}]})
    assert response.status_code == 503
    assert response.json() == {"detail": "provider 'google' is unavailable: Google detection failed (ResourceExhausted)"}


# --- GET /v1/providers -------------------------------------------------------------------------------------------------------------------

async def test_providers_lists_detection_models_the_default_and_the_combined_call(make_api):
    api = make_api(DEFAULT_DETECTION_PROVIDER="bhashini", DEFAULT_DETECTION_MODEL=TLD_MODEL)
    body = (await api.client.get("/v1/providers")).json()
    assert body["defaults"]["detection"] == {"provider": "bhashini", "model": TLD_MODEL}
    (listed,) = body["providers"]
    assert listed["tasks"]["detection"] == [{"model": DETECTION_MODEL, "languages": None}, {"model": TLD_MODEL, "languages": None}]
    assert listed["transliterate_translate"] is True
