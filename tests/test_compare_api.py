"""POST /v1/compare on the real app with fake providers: side by side outputs, one target down, validation, limits, auth, summary."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field

import httpx
import pytest
from fastapi import FastAPI
from starlette.middleware.base import BaseHTTPMiddleware

from tests.conftest import TEST_AUTH, make_settings
from tests.helpers_core import HI, KN, FakeProvider
from translation_service.auth import get_auth_context
from translation_service.errors import ProviderError, missing_authorization
from translation_service.main import create_app
from translation_service.providers.base import Task
from translation_service.providers.registry import ProviderRegistry
from translation_service.tracing import RequestSummary


def upper(task: Task, texts: list[str]) -> list[str]:
    return [f"A:{text}" for text in texts]


def lower(task: Task, texts: list[str]) -> list[str]:
    return [f"B:{text}" for text in texts]


def down(task: Task, texts: list[str]) -> list[str]:
    raise ProviderError("boom", "service")


def bad_text(task: Task, texts: list[str]) -> list[str]:
    if len(texts) > 1:
        raise ProviderError("rejected", "bad_request")
    if texts[0] == "bad":
        raise ProviderError("this text is not accepted", "bad_request")
    return [f"A:{texts[0]}"]


@dataclass
class Api:
    client: httpx.AsyncClient
    providers: dict[str, FakeProvider]
    summaries: list[RequestSummary] = field(default_factory=list)

    async def compare(self, **body):
        base = {
            "task": "translate", "source_language": "kn", "items": [{"id": "a", "text": KN}],
            "targets": [{"provider": "p1", "model": "m1"}, {"provider": "p2", "model": "m1"}],
        }
        return await self.client.post("/v1/compare", json={**base, **body})

    @property
    def summary(self) -> RequestSummary:
        return self.summaries[-1]


@pytest.fixture
async def make_api(override_auth):
    """`make_api(providers, authenticate=True, **settings)` -> (Api, app). Defaults: p1 (m1, m2), p2 (m1); compare on."""
    opened: list[httpx.AsyncClient] = []

    def build(providers: dict[str, FakeProvider] | None = None, authenticate: bool = True, **settings) -> tuple[Api, FastAPI]:
        if providers is None:
            providers = {
                "p1": FakeProvider(name="p1", translation_models=("m1", "m2"), handler=upper),
                "p2": FakeProvider(name="p2", translation_models=("m1",), handler=lower),
            }
        settings = {"ENABLE_COMPARE": True, **settings}
        app = create_app(make_settings(**settings), registry=ProviderRegistry(dict(providers)))
        if authenticate:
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
        return Api(client, providers, summaries), app

    yield build
    for client in opened:
        await client.aclose()


@pytest.fixture
def api(make_api):
    return make_api()[0]


# --- disabled ----------------------------------------------------------------------------------------------------------------------

async def test_disabled_compare_is_a_404_that_looks_like_a_missing_route(make_api):
    api, _ = make_api(ENABLE_COMPARE=False)
    response = await api.compare()
    assert response.status_code == 404
    assert response.json() == {"detail": "Not found."}
    assert api.providers["p1"].calls == []


async def test_disabled_compare_hides_validation_errors_and_missing_credentials(make_api):
    api, _ = make_api(ENABLE_COMPARE=False, authenticate=False)
    response = await api.client.post("/v1/compare", json={"nonsense": True})
    assert response.status_code == 404
    assert response.json() == {"detail": "Not found."}


# --- happy path --------------------------------------------------------------------------------------------------------------------

async def test_two_providers_side_by_side(api):
    response = await api.compare(items=[{"id": "x", "text": KN}, {"id": "y", "text": HI}])
    assert response.status_code == 200
    body = response.json()
    assert body["request_id"].startswith("req_")
    assert (body["task"], body["source_language"], body["target_language"]) == ("translate", "kn", "en")
    assert body["results"] == [
        {"id": "x", "outputs": [
            {"provider": "p1", "model": "m1", "status": "ok", "text": f"A:{KN}"},
            {"provider": "p2", "model": "m1", "status": "ok", "text": f"B:{KN}"}]},
        {"id": "y", "outputs": [
            {"provider": "p1", "model": "m1", "status": "ok", "text": f"A:{HI}"},
            {"provider": "p2", "model": "m1", "status": "ok", "text": f"B:{HI}"}]},
    ]
    assert body["targets"] == [
        {"provider": "p1", "model": "m1", "failed": 0, "ok": 2},
        {"provider": "p2", "model": "m1", "failed": 0, "ok": 2},
    ]


async def test_two_models_of_one_provider_are_two_targets(api):
    response = await api.compare(targets=[{"provider": "p1", "model": "m1"}, {"provider": "p1", "model": "m2"}])
    assert response.status_code == 200
    assert [(o["provider"], o["model"]) for o in response.json()["results"][0]["outputs"]] == [("p1", "m1"), ("p1", "m2")]


async def test_outputs_keep_the_order_of_targets_not_of_finishing(make_api):
    slow = FakeProvider(name="p1", translation_models=("m1",), handler=upper, delay=0.05)
    fast = FakeProvider(name="p2", translation_models=("m1",), handler=lower)
    api, _ = make_api({"p1": slow, "p2": fast})
    response = await api.compare()
    assert [o["provider"] for o in response.json()["results"][0]["outputs"]] == ["p1", "p2"]
    response = await api.compare(targets=[{"provider": "p2", "model": "m1"}, {"provider": "p1", "model": "m1"}])
    assert [o["provider"] for o in response.json()["results"][0]["outputs"]] == ["p2", "p1"]
    assert [t["provider"] for t in response.json()["targets"]] == ["p2", "p1"]


async def test_targets_run_concurrently(make_api):
    p1 = FakeProvider(name="p1", translation_models=("m1",), handler=upper, delay=0.2)
    p2 = FakeProvider(name="p2", translation_models=("m1",), handler=lower, delay=0.2)
    api, _ = make_api({"p1": p1, "p2": p2})
    started = asyncio.get_running_loop().time()
    response = await api.compare()
    elapsed = asyncio.get_running_loop().time() - started
    assert response.status_code == 200
    assert elapsed < 0.35


async def test_transliterate_task_uses_transliteration_models(make_api):
    providers = {
        "p1": FakeProvider(name="p1", transliteration_models=("x1",), handler=upper),
        "p2": FakeProvider(name="p2", transliteration_models=("x9",), handler=lower),
    }
    api, _ = make_api(providers)
    response = await api.compare(task="transliterate", targets=[{"provider": "p1", "model": "x1"}, {"provider": "p2", "model": "x9"}])
    assert response.status_code == 200
    assert response.json()["task"] == "transliterate"
    assert [o["text"] for o in response.json()["results"][0]["outputs"]] == [f"A:{KN}", f"B:{KN}"]
    assert providers["p1"].calls[0][0] is Task.TRANSLITERATE


async def test_compare_has_no_glossary_option_and_never_touches_the_glossary(make_api):
    api, app = make_api()
    app.state.glossary_applier = None      # any use would raise
    assert (await api.compare(options={"glossary": "replace"})).status_code == 422
    assert (await api.compare()).status_code == 200


# --- failures ----------------------------------------------------------------------------------------------------------------------

async def test_one_target_down_does_not_fail_the_call(make_api):
    api, _ = make_api({
        "p1": FakeProvider(name="p1", translation_models=("m1",), handler=down),
        "p2": FakeProvider(name="p2", translation_models=("m1",), handler=lower),
    })
    response = await api.compare(items=[{"id": "x", "text": KN}, {"id": "y", "text": HI}])
    assert response.status_code == 200
    body = response.json()
    for result in body["results"]:
        failed, ok = result["outputs"]
        assert failed == {"provider": "p1", "model": "m1", "status": "failed", "error": {"kind": "service", "message": "boom"}}
        assert ok["status"] == "ok" and ok["text"].startswith("B:") and "error" not in ok
    assert body["targets"] == [
        {"provider": "p1", "model": "m1", "failed": 2, "ok": 0},
        {"provider": "p2", "model": "m1", "failed": 0, "ok": 2},
    ]
    assert api.summary.failed_items == 2
    assert api.summary.error_kind is None


@pytest.mark.parametrize("kind", ["auth", "quota", "service"])
async def test_the_error_kind_of_a_down_target_is_kept(make_api, kind):
    def raising(task, texts):
        raise ProviderError("refused", kind)

    api, _ = make_api({
        "p1": FakeProvider(name="p1", translation_models=("m1",), handler=raising),
        "p2": FakeProvider(name="p2", translation_models=("m1",), handler=lower),
    })
    output = (await api.compare()).json()["results"][0]["outputs"][0]
    assert output["error"] == {"kind": kind, "message": "refused"}


async def test_every_target_down_is_still_a_200_with_everything_failed(make_api):
    api, _ = make_api({
        "p1": FakeProvider(name="p1", translation_models=("m1",), handler=down),
        "p2": FakeProvider(name="p2", translation_models=("m1",), handler=down),
    })
    response = await api.compare()
    assert response.status_code == 200
    assert [o["status"] for o in response.json()["results"][0]["outputs"]] == ["failed", "failed"]
    assert api.summary.failed_items == 2
    assert api.summary.error_kind == "service"


async def test_a_bad_text_fails_only_its_item_in_that_target(make_api):
    api, _ = make_api({
        "p1": FakeProvider(name="p1", translation_models=("m1",), handler=bad_text),
        "p2": FakeProvider(name="p2", translation_models=("m1",), handler=lower),
    })
    response = await api.compare(items=[{"id": "x", "text": "bad"}, {"id": "y", "text": "fine"}])
    first, second = response.json()["results"]
    assert first["outputs"][0]["status"] == "failed" and first["outputs"][0]["error"]["kind"] == "bad_request"
    assert first["outputs"][1] == {"provider": "p2", "model": "m1", "status": "ok", "text": "B:bad"}
    assert second["outputs"][0] == {"provider": "p1", "model": "m1", "status": "ok", "text": "A:fine"}
    assert response.json()["targets"][0] == {"provider": "p1", "model": "m1", "failed": 1, "ok": 1}


async def test_a_text_over_the_length_limit_fails_in_every_target_without_a_call(make_api):
    api, _ = make_api(MAX_TEXT_CHARS=5)
    response = await api.compare(items=[{"id": "x", "text": "abcdefgh"}, {"id": "y", "text": "abc"}])
    assert response.status_code == 200
    assert [o["status"] for o in response.json()["results"][0]["outputs"]] == ["failed", "failed"]
    assert [o["status"] for o in response.json()["results"][1]["outputs"]] == ["ok", "ok"]
    assert api.providers["p1"].calls == [(Task.TRANSLATE, ["abc"])]


# --- validation --------------------------------------------------------------------------------------------------------------------

async def test_unknown_provider_names_the_target_index(api):
    response = await api.compare(targets=[{"provider": "p1", "model": "m1"}, {"provider": "nope", "model": "m1"}])
    assert response.status_code == 422
    assert response.json()["detail"] == "targets[1]: provider 'nope' is not enabled"
    assert api.providers["p1"].calls == []


async def test_model_not_allowed_names_the_target_index(api):
    response = await api.compare(targets=[{"provider": "p1", "model": "m1"}, {"provider": "p2", "model": "m2"}])
    assert response.status_code == 422
    assert response.json()["detail"] == "targets[1]: model 'm2' is not allowed for translation on p2"


async def test_a_transliteration_model_is_not_allowed_for_translate(api):
    response = await api.compare(targets=[{"provider": "p1", "model": "x1"}, {"provider": "p2", "model": "m1"}])
    assert response.status_code == 422
    assert response.json()["detail"].startswith("targets[0]: model 'x1'")


async def test_unsupported_pair_names_the_target_index(make_api):
    api, _ = make_api({
        "p1": FakeProvider(name="p1", translation_models=("m1",), handler=upper),
        "p2": FakeProvider(name="p2", translation_models=("m1",), handler=lower, supported=False),
    })
    response = await api.compare()
    assert response.status_code == 422
    assert response.json()["detail"].startswith("targets[1]: language pair kn -> en is not supported by model 'm1' on p2")
    assert api.providers["p1"].calls == []


async def test_same_source_and_target_language_is_unsupported(api):
    response = await api.compare(target_language="kn")
    assert response.status_code == 422
    assert response.json()["detail"].startswith("targets[0]: language pair kn -> kn")


@pytest.mark.parametrize("targets", [
    [],
    [{"provider": "p1", "model": "m1"}],
    [{"provider": "p1", "model": "m1"}, {"provider": "p1", "model": "m1"}],
    [{"provider": "p1", "model": "m1"}, {"provider": "", "model": "m1"}],
    [{"provider": "p1", "model": "m1"}, {"provider": "p2", "model": "m1", "extra": 1}],
])
async def test_bad_target_lists_are_422_without_calls(api, targets):
    response = await api.compare(targets=targets)
    assert response.status_code == 422
    assert api.providers["p1"].calls == [] and api.providers["p2"].calls == []


async def test_duplicate_item_ids_are_422(api):
    response = await api.compare(items=[{"id": "a", "text": KN}, {"id": "a", "text": HI}])
    assert response.status_code == 422
    assert "unique" in str(response.json())


@pytest.mark.parametrize("body", [
    {"task": "summarise"},
    {"items": []},
    {"items": [{"id": "a", "text": "   "}]},
    {"source_language": "not a code"},
    {"target_language": ""},
    {"unknown_field": 1},
])
async def test_malformed_bodies_are_422(api, body):
    assert (await api.compare(**body)).status_code == 422


async def test_missing_task_is_422(api):
    targets = [{"provider": "p1", "model": "m1"}, {"provider": "p2", "model": "m1"}]
    response = await api.client.post(
        "/v1/compare", json={"source_language": "kn", "items": [{"id": "a", "text": KN}], "targets": targets})
    assert response.status_code == 422


# --- limits ------------------------------------------------------------------------------------------------------------------------

async def test_too_many_items_is_422_and_the_limit_is_inclusive(make_api):
    api, _ = make_api(COMPARE_MAX_ITEMS=2)
    items = [{"id": f"i{n}", "text": KN} for n in range(3)]
    response = await api.compare(items=items)
    assert response.status_code == 422
    assert response.json()["detail"] == "too many items: 3 (the maximum for compare is 2)"
    assert api.providers["p1"].calls == []
    assert (await api.compare(items=items[:2])).status_code == 200


async def test_too_many_targets_is_422_and_the_limit_is_inclusive(make_api):
    api, _ = make_api(COMPARE_MAX_TARGETS=2)
    three = [{"provider": "p1", "model": "m1"}, {"provider": "p1", "model": "m2"}, {"provider": "p2", "model": "m1"}]
    response = await api.compare(targets=three)
    assert response.status_code == 422
    assert response.json()["detail"] == "too many targets: 3 (the maximum for compare is 2)"
    assert api.providers["p1"].calls == []
    assert (await api.compare(targets=three[:2])).status_code == 200


# --- auth --------------------------------------------------------------------------------------------------------------------------

async def test_credentials_are_required(make_api):
    api, app = make_api(authenticate=False)

    async def refuse():
        raise missing_authorization()

    app.dependency_overrides[get_auth_context] = refuse     # a stub with the behaviour of the real dependency without a header
    response = await api.compare()
    assert response.status_code == 401
    assert response.json() == {"detail": "Missing or malformed Authorization header."}
    assert api.providers["p1"].calls == []


# --- summary -----------------------------------------------------------------------------------------------------------------------

async def test_summary_fields(api):
    response = await api.compare(
        items=[{"id": "x", "text": KN}, {"id": "y", "text": "abc"}], trace={"caller_trace_id": "trace-9"},
        targets=[{"provider": "p1", "model": "m1"}, {"provider": "p2", "model": "m1"}])
    assert response.status_code == 200
    summary = api.summary
    assert summary.endpoint.endswith("/v1/compare")
    assert (summary.provider, summary.model) == ("compare", "p1/m1,p2/m1")
    assert (summary.source_language, summary.target_language) == ("kn", "en")
    assert summary.items == 2
    assert summary.chars == len(KN) + 3
    assert summary.failed_items == 0
    assert summary.caller_trace_id == "trace-9"
    assert summary.tenant_id == TEST_AUTH.tenant_id
    assert summary.service_id == str(TEST_AUTH.service_id)
    assert summary.error_kind is None


async def test_summary_model_is_kept_short(make_api):
    long_model = "m" * 190
    api, _ = make_api({
        "p1": FakeProvider(name="p1", translation_models=(long_model,), handler=upper),
        "p2": FakeProvider(name="p2", translation_models=(long_model,), handler=lower),
    })
    await api.compare(targets=[{"provider": "p1", "model": long_model}, {"provider": "p2", "model": long_model}])
    assert len(api.summary.model) == 200


async def test_rejected_request_summary_has_bad_request_kind(api):
    await api.compare(targets=[{"provider": "p1", "model": "m1"}, {"provider": "nope", "model": "m1"}])
    assert api.summary.error_kind == "bad_request"


async def test_texts_are_not_logged(make_api, caplog):
    caplog.set_level("DEBUG")
    api, _ = make_api()
    await api.compare(items=[{"id": "x", "text": "text-that-must-not-leak"}])
    assert "text-that-must-not-leak" not in caplog.text
