"""Request path details that earlier tests did not pin: schema limits, trace id precedence, core edge cases, status mapping."""
from __future__ import annotations

import asyncio
import json

import httpx
import pytest
from pydantic import ValidationError
from starlette.middleware.base import BaseHTTPMiddleware

from tests.conftest import make_settings
from tests.helpers_core import HI, KN, TRANSLATION_MODEL, FakeGlossary, FakeProvider, Script, echo, make_items, ok_body
from translation_service.core import _chunks, execute_task
from translation_service.errors import ERROR_BAD_REQUEST, ERROR_SERVICE, ProviderError
from translation_service.main import create_app
from translation_service.providers.base import Task
from translation_service.providers.bhashini import BhashiniProvider
from translation_service.providers.google import GoogleProvider
from translation_service.providers.registry import ProviderRegistry, build_registry
from translation_service.request_log import build_row
from translation_service.schemas import Item, ItemError, TraceInput, TranslateRequest, TransliterateRequest
from translation_service.tracing import REQUEST_ID_HEADER, RequestSummary


def request_body(**changes) -> dict:
    body = {"provider": "bhashini", "model": TRANSLATION_MODEL, "source_language": "kn", "items": [{"id": "a", "text": KN}]}
    return {**body, **changes}


# --- 1. schema limits -------------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("char", ["\x00", "\x7f", "\x0b", "\x0c"])
def test_a_text_with_a_control_character_is_refused(char):
    with pytest.raises(ValidationError):
        Item(id="a", text=f"fine{char}text")


@pytest.mark.parametrize("char", ["\t", "\n", "\r"])
def test_tab_and_line_breaks_are_allowed_in_a_text(char):
    assert Item(id="a", text=f"two{char}lines").text == f"two{char}lines"


@pytest.mark.parametrize("item_id", [" a", "a ", " a ", "a\x00b", "a\x7f"])
def test_an_id_with_edge_spaces_or_control_characters_is_refused(item_id):
    with pytest.raises(ValidationError):
        Item(id=item_id, text="x")


def test_an_id_may_have_200_characters_but_not_201():
    assert Item(id="i" * 200, text="x").id == "i" * 200
    with pytest.raises(ValidationError):
        Item(id="i" * 201, text="x")


@pytest.mark.parametrize("trace_id", ["   ", "a\x7fb", "t" * 201, "caf\u00e9", ""])
def test_a_bad_caller_trace_id_is_refused(trace_id):
    with pytest.raises(ValidationError):
        TraceInput(caller_trace_id=trace_id)


def test_a_caller_trace_id_of_200_printable_characters_is_accepted():
    assert TraceInput(caller_trace_id="t " * 100).caller_trace_id == "t " * 100
    assert TraceInput(caller_trace_id="t" * 200).caller_trace_id == "t" * 200


@pytest.mark.parametrize("code", ["k", "abcd", "kn-x", "kn\n", "kn ", "", "k1", "kn-", "en-IN-extra-more-parts-than-allowed"])
def test_a_malformed_language_code_is_refused(code):
    with pytest.raises(ValidationError):
        TranslateRequest(**request_body(source_language=code))
    with pytest.raises(ValidationError):
        TransliterateRequest(**request_body(target_language=code))


@pytest.mark.parametrize("code", ["mni-Mtei", "en-IN", "kn", "mni"])
def test_a_well_formed_language_code_passes_the_schema(code):
    assert TranslateRequest(**request_body(source_language=code)).source_language == code


def test_a_text_of_zero_width_characters_only_is_refused_but_one_inside_a_word_is_kept():
    with pytest.raises(ValidationError):
        Item(id="a", text="\u200b\u200b")
    with pytest.raises(ValidationError):
        Item(id="a", text=" \u200c\u200d\ufeff ")
    assert Item(id="a", text="ಕ\u200cಷ").text == "ಕ\u200cಷ"


def test_an_error_kind_outside_the_known_kinds_is_refused():
    with pytest.raises(ValidationError):
        ItemError(kind="bogus", message="x")
    assert ItemError(kind=ERROR_SERVICE, message="x").kind == ERROR_SERVICE


@pytest.fixture
async def real_client(override_auth):
    """The real app with the real Bhashini adapter on a transport that must never be reached (every request here ends at validation)."""
    settings = make_settings()
    provider = BhashiniProvider(settings, transport=Script().transport())
    app = override_auth(create_app(settings, registry=ProviderRegistry({"bhashini": provider}), glossary_applier=FakeGlossary()))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        yield client
    await provider.aclose()


@pytest.mark.parametrize("changes", [
    {"options": {"glossary": "auto"}},
    {"provider": "", "model": TRANSLATION_MODEL},
    {"provider": "bhashini", "model": ""},
    {"items": [{"id": "a", "text": "bad\x0bchar"}]},
    {"items": [{"id": "a", "text": "\u200b"}]},
    {"items": [{"id": " a", "text": KN}]},
    {"trace": {"caller_trace_id": "   "}},
    {"source_language": "kn\n"},
])
async def test_the_api_answers_422_for_each_refused_field(real_client, changes):
    response = await real_client.post("/v1/translate", json=request_body(**changes))
    assert response.status_code == 422


async def test_the_api_accepts_a_zwnj_inside_a_word(real_client):
    response = await real_client.post("/v1/translate", json=request_body(items=[{"id": "a", "text": "ಕ\u200cಷ"}]))
    assert response.status_code == 200


async def test_mni_mtei_passes_the_schema_and_is_refused_as_an_unsupported_pair(override_auth):
    settings = make_settings()
    registry = build_registry(settings)
    app = override_auth(create_app(settings, registry=registry, glossary_applier=FakeGlossary()))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post("/v1/translate", json=request_body(source_language="mni-Mtei"))
    await registry.aclose()
    assert response.status_code == 422
    assert response.json()["detail"] == (
        f"language pair mni-Mtei -> en is not supported by model '{TRANSLATION_MODEL}' on bhashini for translation")


# --- 2. trace id precedence ----------------------------------------------------------------------------------------------------------

@pytest.fixture
def traced(override_auth, capsys):
    """`await traced(headers, body_trace)` -> (summary, the 'request' log line, the row built from the summary)."""
    async def send(headers: dict[str, str], trace: dict | None):
        provider = FakeProvider(name="bhashini", translation_models=(TRANSLATION_MODEL,))
        app = override_auth(create_app(make_settings(), registry=ProviderRegistry({"bhashini": provider}), glossary_applier=FakeGlossary()))
        summaries: list[RequestSummary] = []

        class Capture(BaseHTTPMiddleware):
            async def dispatch(self, request, call_next):
                response = await call_next(request)
                summaries.append(request.state.summary)
                return response

        app.add_middleware(Capture)
        body = request_body() if trace is None else request_body(trace=trace)
        capsys.readouterr()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post("/v1/translate", json=body, headers=headers)
        assert response.status_code == 200
        lines = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.startswith("{")]
        line = next(entry for entry in lines if entry["event"] == "request")
        row = build_row(summaries[-1], request_id=response.headers[REQUEST_ID_HEADER], http_status=200, latency_ms=1)
        return summaries[-1], line, row
    return send


async def test_the_body_trace_id_wins_over_the_header(traced):
    summary, line, row = await traced({REQUEST_ID_HEADER: "from-header"}, {"caller_trace_id": "from-body"})
    assert (summary.caller_trace_id, line["caller_trace_id"], row.caller_trace_id) == ("from-body", "from-body", "from-body")


async def test_the_header_is_used_when_the_body_has_no_trace(traced):
    summary, line, row = await traced({REQUEST_ID_HEADER: "from-header"}, None)
    assert (summary.caller_trace_id, line["caller_trace_id"], row.caller_trace_id) == ("from-header", "from-header", "from-header")


async def test_the_header_is_used_when_the_body_trace_has_no_id(traced):
    summary, line, row = await traced({REQUEST_ID_HEADER: "from-header"}, {})
    assert (summary.caller_trace_id, line["caller_trace_id"], row.caller_trace_id) == ("from-header", "from-header", "from-header")


async def test_without_a_header_or_a_body_id_the_trace_id_is_null(traced):
    summary, line, row = await traced({}, None)
    assert summary.caller_trace_id is None and line["caller_trace_id"] is None and row.caller_trace_id is None


# --- 3. core edge cases -------------------------------------------------------------------------------------------------------------

async def run(provider: FakeProvider, items, **settings):
    configured = make_settings(**settings)
    return await execute_task(Task.TRANSLATE, provider=provider, model="m1", source="kn", target="en", items=items, settings=configured,
                              limiter=asyncio.Semaphore(configured.MAX_CONCURRENT_PROVIDER_CALLS))


async def test_more_outputs_than_texts_is_a_service_failure_and_not_a_crash():
    provider = FakeProvider(handler=lambda task, texts: [*echo(task, texts), "extra"])
    with pytest.raises(ProviderError) as err:
        await run(provider, make_items("a", "b"))
    assert err.value.kind == ERROR_SERVICE and str(err.value) == "asked for 2 outputs, got 3"


def test_chunks_fill_the_character_limit_exactly_and_split_above_it():
    exact = make_items("a" * 5, "b" * 5)
    assert _chunks(exact, [0, 1], 100, 10) == [[0, 1]]
    over = make_items("a" * 5, "b" * 6)
    assert _chunks(over, [0, 1], 100, 10) == [[0], [1]]


def test_chunks_without_a_character_limit_split_on_the_batch_size_only():
    items = make_items(*["x" * 4000 for _ in range(5)])
    assert _chunks(items, [0, 1, 2, 3, 4], 2, None) == [[0, 1], [2, 3], [4]]


async def test_when_chunks_fail_differently_the_error_of_the_first_chunk_is_raised_whatever_finishes_first():
    class Staggered(FakeProvider):
        async def translate(self, texts, source, target, model):
            await asyncio.sleep(0.05 if texts[0] == "a" else 0.0)      # the first chunk fails last
            raise ProviderError(f"failure of {texts[0]}", ERROR_SERVICE)

    with pytest.raises(ProviderError) as err:
        await run(Staggered(batch_size=1), make_items("a", "b", "c"))
    assert err.value.message == "failure of a"


async def test_after_a_partial_deadline_the_unfinished_items_are_service_timeouts():
    class SecondChunkHangs(FakeProvider):
        async def translate(self, texts, source, target, model):
            if texts[0] == "b":
                await asyncio.sleep(5)
            return await super().translate(texts, source, target, model)

    outcomes = await run(SecondChunkHangs(batch_size=1), make_items("a", "b"), REQUEST_TIMEOUT_SECONDS=0.2,
                         BHASHINI_TIMEOUT_SECONDS=0.2, GOOGLE_TIMEOUT_SECONDS=0.2)
    assert outcomes[0].status == "ok"
    assert outcomes[1].status == "failed"
    assert (outcomes[1].error.kind, outcomes[1].error.message) == ("service", "request timeout")


# --- 4. providers ---------------------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("status", [451, 499])
async def test_other_client_errors_are_bad_requests_with_one_call(status):
    script = Script([(status, b"{}"), (200, ok_body(["never"]))])
    p = BhashiniProvider(make_settings(PROVIDER_RETRY_BACKOFF_SECONDS=0.0, BHASHINI_MAX_RETRIES=3), transport=script.transport())
    with pytest.raises(ProviderError) as err:
        await p.translate([KN, HI], "kn", "en", TRANSLATION_MODEL)
    assert err.value.kind == ERROR_BAD_REQUEST and str(err.value) == f"HTTP {status}"
    assert len(script.requests) == 1


def test_google_does_not_transliterate_even_with_a_translation_model_name():
    provider = GoogleProvider(make_settings(GOOGLE_PROJECT_ID="p"), client=object())
    assert provider.supports(Task.TRANSLATE, "kn", "en", "general/nmt") is True
    assert provider.supports(Task.TRANSLITERATE, "kn", "en", "general/nmt") is False


# --- 5. the summary of a rejected request ---------------------------------------------------------------------------------------------

async def test_too_many_items_is_a_422_whose_summary_and_row_carry_error_kind_bad_request(override_auth, capsys):
    provider = FakeProvider(name="bhashini", translation_models=(TRANSLATION_MODEL,))
    app = override_auth(create_app(make_settings(MAX_ITEMS_PER_REQUEST=2), registry=ProviderRegistry({"bhashini": provider}),
                                   glossary_applier=FakeGlossary()))
    summaries: list[RequestSummary] = []

    class Capture(BaseHTTPMiddleware):
        async def dispatch(self, request, call_next):
            response = await call_next(request)
            summaries.append(request.state.summary)
            return response

    app.add_middleware(Capture)
    capsys.readouterr()
    items = [{"id": f"i{n}", "text": KN} for n in range(3)]
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post("/v1/translate", json=request_body(items=items))
    assert response.status_code == 422 and provider.calls == []
    assert summaries[-1].error_kind == "bad_request"
    row = build_row(summaries[-1], request_id="r", http_status=422, latency_ms=1)
    assert row.error_kind == "bad_request" and row.items == 3
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.startswith("{")]
    assert next(entry for entry in lines if entry["event"] == "request")["error_kind"] == "bad_request"

