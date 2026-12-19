"""BhashiniProvider against an httpx MockTransport: no network, no real token. Texts are made-up words."""
from __future__ import annotations

import json
import logging

import httpx
import pytest
from pydantic import SecretStr

from tests.conftest import make_settings
from tests.helpers_core import HI, KN, TRANSLATION_MODEL, TRANSLITERATION_MODEL, Script, ok_body
from translation_service.errors import ERROR_AUTH, ERROR_BAD_REQUEST, ERROR_QUOTA, ERROR_SERVICE, ProviderError
from translation_service.providers import bhashini
from translation_service.providers.base import Provider, Task
from translation_service.providers.bhashini import BhashiniProvider

TOKEN = "secret-token-value-123"


def provider(script: Script, **settings) -> BhashiniProvider:
    settings.setdefault("PROVIDER_RETRY_BACKOFF_SECONDS", 0.0)
    return BhashiniProvider(make_settings(BHASHINI_TOKEN=TOKEN, **settings), transport=script.transport())


# --- request format ----------------------------------------------------------------------------------------------------------

async def test_translate_request_format_and_output_order():
    script = Script()
    out = await provider(script).translate([KN, HI], "kn", "en", TRANSLATION_MODEL)
    assert out == [f"EN:{KN}", f"EN:{HI}"]
    payload, headers = script.requests[0]
    assert payload == {
        "pipelineTasks": [{"taskType": "translation", "config": {
            "language": {"sourceLanguage": "kn", "targetLanguage": "en"}, "serviceId": TRANSLATION_MODEL}}],
        "inputData": {"input": [{"source": KN}, {"source": HI}]},
    }
    assert headers["Authorization"] == TOKEN          # the raw token, no "Bearer"
    assert headers["content-type"] == "application/json"


async def test_transliterate_request_format():
    script = Script()
    await provider(script).transliterate(["mysuru"], "en", "kn", TRANSLITERATION_MODEL)
    task = script.requests[0][0]["pipelineTasks"][0]
    assert task["taskType"] == "transliteration"
    assert task["config"]["serviceId"] == TRANSLITERATION_MODEL
    assert task["config"]["language"] == {"sourceLanguage": "en", "targetLanguage": "kn"}


async def test_the_request_goes_to_the_configured_url():
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, str(request.url)))
        return httpx.Response(200, content=ok_body(["done"]))

    p = BhashiniProvider(make_settings(BHASHINI_TOKEN=TOKEN, BHASHINI_URL="https://example.invalid/pipeline"),
                         transport=httpx.MockTransport(handler))
    await p.translate(["a"], "kn", "en", TRANSLATION_MODEL)
    assert seen == [("POST", "https://example.invalid/pipeline")]


async def test_batches_are_split_and_joined_in_order():
    script = Script()
    texts = [f"t{i}" for i in range(7)]
    out = await provider(script, BHASHINI_MAX_BATCH_SIZE=3).translate(texts, "kn", "en", TRANSLATION_MODEL)
    assert out == [f"EN:{x}" for x in texts]
    assert [len(p["inputData"]["input"]) for p, _ in script.requests] == [3, 3, 1]


async def test_no_texts_makes_no_call():
    script = Script()
    assert await provider(script).translate([], "kn", "en", TRANSLATION_MODEL) == []
    assert script.requests == []


async def test_list_target_takes_the_first_item():
    body = json.dumps({"pipelineResponse": [{"output": [{"target": ["first", "second"]}]}]}).encode()
    assert await provider(Script([(200, body)])).translate(["a"], "kn", "en", TRANSLATION_MODEL) == ["first"]


async def test_texts_must_be_strings():
    with pytest.raises(ValueError, match="strings"):
        await provider(Script()).translate([5], "kn", "en", TRANSLATION_MODEL)  # type: ignore[list-item]


# --- model and language checks (no call is made) -----------------------------------------------------------------------------

async def test_a_model_outside_the_allow_list_is_never_sent():
    script = Script()
    with pytest.raises(ProviderError) as err:
        await provider(script).translate(["a"], "kn", "en", "someone/elses-model")
    assert err.value.kind == ERROR_BAD_REQUEST
    assert "someone/elses-model" not in str(err.value)
    assert script.requests == []


async def test_a_transliteration_model_is_not_accepted_for_translation():
    script = Script()
    with pytest.raises(ProviderError) as err:
        await provider(script).translate(["a"], "kn", "en", TRANSLITERATION_MODEL)
    assert err.value.kind == ERROR_BAD_REQUEST and script.requests == []


async def test_an_unsupported_pair_is_a_bad_request_without_a_call():
    script = Script()
    with pytest.raises(ProviderError) as err:
        await provider(script).translate(["a"], "ur", "en", TRANSLATION_MODEL)       # Indic-trans-v4 has no Urdu
    assert err.value.kind == ERROR_BAD_REQUEST and "ur->en" in str(err.value)
    assert script.requests == []


def test_models_come_from_the_settings_per_task():
    p = provider(Script(), BHASHINI_TRANSLATION_MODELS="bhashini/iiith/nmt-all",
                 BHASHINI_TRANSLITERATION_MODELS="ai4bharat/indicxlit--cpu-fsv2")
    assert p.models(Task.TRANSLATE) == ("bhashini/iiith/nmt-all",)
    assert p.models(Task.TRANSLITERATE) == ("ai4bharat/indicxlit--cpu-fsv2",)


def test_supports_follows_the_language_table_of_the_model():
    p = provider(Script())
    assert p.supports(Task.TRANSLATE, "kn", "en", TRANSLATION_MODEL)
    assert not p.supports(Task.TRANSLATE, "en", "en", TRANSLATION_MODEL)
    assert not p.supports(Task.TRANSLATE, "ur", "en", TRANSLATION_MODEL)
    assert p.supports(Task.TRANSLATE, "ur", "en", "bhashini/iiith/nmt-all")
    assert p.supports(Task.TRANSLITERATE, "kn", "hi", TRANSLITERATION_MODEL)       # any pair of the 24 languages
    assert not p.supports(Task.TRANSLATE, "kn", "en", "unknown/model")


def test_languages_are_sorted_and_none_for_an_unknown_model():
    p = provider(Script())
    codes = p.languages(Task.TRANSLATE, TRANSLATION_MODEL)
    assert codes == tuple(sorted(codes)) and "kn" in codes and len(codes) == 19
    assert p.languages(Task.TRANSLATE, "unknown/model") is None


def test_chunking_hints_for_the_core():
    p = provider(Script(), BHASHINI_MAX_BATCH_SIZE=7)
    assert p.batch_size == 7
    assert p.max_chars is None


def test_the_adapter_follows_the_provider_protocol():
    assert isinstance(provider(Script()), Provider)
    assert provider(Script()).name == "bhashini"


# --- retries -----------------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("failure", [
    (503, b""), (500, b"oops"), (429, b""), (408, b""), TimeoutError("slow"), OSError("down"),
    httpx.ReadTimeout("slow"), httpx.ConnectError("refused"), httpx.RemoteProtocolError("closed"),
])
async def test_retry_then_success(failure):
    script = Script([failure, (200, ok_body(["done"]))])
    assert await provider(script, BHASHINI_MAX_RETRIES=2).translate(["a"], "kn", "en", TRANSLATION_MODEL) == ["done"]
    assert len(script.requests) == 2


async def test_retries_are_bounded_and_the_error_is_safe():
    script = Script([(503, b"")])
    with pytest.raises(ProviderError) as err:
        await provider(script, BHASHINI_MAX_RETRIES=2).translate([KN], "kn", "en", TRANSLATION_MODEL)
    assert len(script.requests) == 3                  # the first try plus two retries
    assert err.value.kind == ERROR_SERVICE
    assert str(err.value) == "HTTP 503 (gave up after 3 attempt(s))"
    assert KN not in str(err.value)


async def test_zero_retries_means_one_attempt():
    script = Script([(503, b"")])
    with pytest.raises(ProviderError):
        await provider(script, BHASHINI_MAX_RETRIES=0).translate(["a"], "kn", "en", TRANSLATION_MODEL)
    assert len(script.requests) == 1


async def test_backoff_doubles(monkeypatch):
    sleeps = []

    async def fake_sleep(seconds):
        sleeps.append(seconds)

    monkeypatch.setattr("translation_service.providers.bhashini.asyncio.sleep", fake_sleep)
    script = Script([(500, b"")])
    with pytest.raises(ProviderError):
        await provider(script, BHASHINI_MAX_RETRIES=3, PROVIDER_RETRY_BACKOFF_SECONDS=0.5).translate(["a"], "kn", "en", TRANSLATION_MODEL)
    assert sleeps == [0.5, 1.0, 2.0]


async def test_a_rate_limit_that_lasts_is_a_quota_error_after_the_retries():
    script = Script([(429, b"")])
    with pytest.raises(ProviderError) as err:
        await provider(script, BHASHINI_MAX_RETRIES=2).translate(["a"], "kn", "en", TRANSLATION_MODEL)
    assert err.value.kind == ERROR_QUOTA and len(script.requests) == 3


async def test_a_timeout_that_lasts_is_a_service_error_with_a_safe_message():
    script = Script([httpx.ReadTimeout(f"slow {TOKEN}")])
    with pytest.raises(ProviderError) as err:
        await provider(script, BHASHINI_MAX_RETRIES=1).translate(["a"], "kn", "en", TRANSLATION_MODEL)
    assert err.value.kind == ERROR_SERVICE
    assert str(err.value) == "timeout (gave up after 2 attempt(s))"


async def test_malformed_json_is_retried_then_fails():
    script = Script([(200, b"<html>gateway</html>")])
    with pytest.raises(ProviderError, match="malformed JSON") as err:
        await provider(script, BHASHINI_MAX_RETRIES=1).translate(["a"], "kn", "en", TRANSLATION_MODEL)
    assert err.value.kind == ERROR_SERVICE and len(script.requests) == 2


# --- status mapping ----------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("status, kind", [
    (401, ERROR_AUTH), (403, ERROR_AUTH), (400, ERROR_BAD_REQUEST), (422, ERROR_BAD_REQUEST), (409, ERROR_BAD_REQUEST),
    # the request itself is rejected (wrong URL or serviceId, wrong route, body too large, wrong content type): never a bad text
    (404, ERROR_SERVICE), (405, ERROR_SERVICE), (413, ERROR_SERVICE), (415, ERROR_SERVICE),
])
async def test_client_errors_are_not_retried_and_carry_their_kind(status, kind):
    script = Script([(status, b"{}"), (200, ok_body(["never"]))])
    with pytest.raises(ProviderError) as err:
        await provider(script, BHASHINI_MAX_RETRIES=3).translate([KN, HI], "kn", "en", TRANSLATION_MODEL)
    assert len(script.requests) == 1                  # a failed batch is never split here: the core isolates the bad text
    assert err.value.kind == kind
    assert str(err.value) == f"HTTP {status}"


async def test_server_errors_and_shape_errors_are_service_kind():
    with pytest.raises(ProviderError) as err:
        await provider(Script([(503, b"")]), BHASHINI_MAX_RETRIES=1).translate(["a"], "kn", "en", TRANSLATION_MODEL)
    assert err.value.kind == ERROR_SERVICE
    with pytest.raises(ProviderError) as err:
        await provider(Script([(200, b'{"x": 1}')])).translate(["a"], "kn", "en", TRANSLATION_MODEL)
    assert err.value.kind == ERROR_SERVICE


async def test_output_count_mismatch_fails_without_retry():
    script = Script([(200, ok_body(["only one"]))])
    with pytest.raises(ProviderError, match="asked for 2 outputs, got 1") as err:
        await provider(script).translate(["a", "b"], "kn", "en", TRANSLATION_MODEL)
    assert err.value.kind == ERROR_SERVICE and len(script.requests) == 1


@pytest.mark.parametrize("payload", [
    json.dumps({"pipelineResponse": []}).encode(),
    json.dumps({"nothing": 1}).encode(),
    json.dumps({"pipelineResponse": [{"output": "text"}]}).encode(),
    json.dumps({"pipelineResponse": [{"output": [{"target": 5}]}]}).encode(),
    json.dumps({"pipelineResponse": [{"output": [{"target": []}]}]}).encode(),
    json.dumps({"pipelineResponse": [{"output": [5]}]}).encode(),
    json.dumps({"pipelineResponse": [3]}).encode(),
    json.dumps([1, 2]).encode(),
    json.dumps("text").encode(),
])
async def test_wrong_shape_fails_with_a_service_error(payload):
    script = Script([(200, payload)])
    with pytest.raises(ProviderError) as err:
        await provider(script).translate(["a"], "kn", "en", TRANSLATION_MODEL)
    assert err.value.kind == ERROR_SERVICE and len(script.requests) == 1


async def test_a_failed_batch_fails_the_whole_call():
    script = Script([(200, ok_body(["a", "b"])), (400, b"")])
    with pytest.raises(ProviderError) as err:
        await provider(script, BHASHINI_MAX_BATCH_SIZE=2).translate(["1", "2", "3"], "kn", "en", TRANSLATION_MODEL)
    assert err.value.kind == ERROR_BAD_REQUEST


# --- the token and the texts stay out of errors, repr and logs --------------------------------------------------------------

async def test_token_never_in_errors_repr_or_logs(caplog):
    caplog.set_level(logging.DEBUG)
    p = provider(Script([OSError(f"connection reset {TOKEN}")]), BHASHINI_MAX_RETRIES=1)
    with pytest.raises(ProviderError) as err:
        await p.translate([KN], "kn", "en", TRANSLATION_MODEL)
    assert TOKEN not in str(err.value) and TOKEN not in repr(err.value)
    assert TOKEN not in repr(err.value.__cause__) and err.value.__suppress_context__
    assert "OSError" in str(err.value)

    bug = provider(Script([RuntimeError(f"header Authorization: {TOKEN}")]))
    with pytest.raises(ProviderError) as err2:
        await bug.translate([KN], "kn", "en", TRANSLATION_MODEL)
    assert TOKEN not in str(err2.value) and "RuntimeError" in str(err2.value)
    assert err2.value.__suppress_context__

    assert TOKEN not in repr(p) and TOKEN not in str(p)
    assert TOKEN not in caplog.text and KN not in caplog.text


async def test_status_error_hides_token_and_text():
    script = Script([(401, f"bad token {TOKEN} {KN}".encode())])
    with pytest.raises(ProviderError) as err:
        await provider(script).translate([KN], "kn", "en", TRANSLATION_MODEL)
    assert TOKEN not in str(err.value) and KN not in str(err.value)


async def test_the_error_body_is_not_read():
    class Spy(httpx.AsyncByteStream):
        read = False

        async def __aiter__(self):
            Spy.read = True
            yield b"x"

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, stream=Spy())

    p = BhashiniProvider(make_settings(BHASHINI_TOKEN=TOKEN), transport=httpx.MockTransport(handler))
    with pytest.raises(ProviderError):
        await p.translate(["a"], "kn", "en", TRANSLATION_MODEL)
    assert Spy.read is False


# --- URL, redirects, response size -------------------------------------------------------------------------------------------

@pytest.mark.parametrize("url", ["http://example.invalid/pipeline", "ftp://example.invalid/x", "example.invalid/pipeline",
                                 "file:///etc/passwd", "https://", "//example.invalid/x"])
def test_only_https_urls_are_accepted(url):
    settings = make_settings(BHASHINI_TOKEN=TOKEN).model_copy(update={"BHASHINI_URL": url})
    with pytest.raises(ValueError, match="https://"):
        BhashiniProvider(settings)


def test_https_url_is_accepted_with_or_without_a_transport():
    BhashiniProvider(make_settings(BHASHINI_TOKEN=TOKEN), transport=Script().transport())
    BhashiniProvider(make_settings(BHASHINI_TOKEN=TOKEN, BHASHINI_URL="HTTPS://example.invalid/pipeline"))
    BhashiniProvider(make_settings(BHASHINI_TOKEN=TOKEN))


@pytest.mark.parametrize("token", ["", "   "])
def test_an_empty_token_is_refused(token):
    settings = make_settings(BHASHINI_TOKEN=TOKEN).model_copy(update={"BHASHINI_TOKEN": SecretStr(token)})
    with pytest.raises(ValueError, match="BHASHINI_TOKEN"):
        BhashiniProvider(settings)


async def test_a_redirect_is_not_followed_and_is_a_non_retried_service_error():
    requested = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested.append(str(request.url))
        return httpx.Response(307, headers={"Location": "https://other.invalid/steal"})

    p = BhashiniProvider(make_settings(BHASHINI_TOKEN=TOKEN, BHASHINI_MAX_RETRIES=3), transport=httpx.MockTransport(handler))
    with pytest.raises(ProviderError, match="redirects are not followed") as err:
        await p.translate(["a"], "kn", "en", TRANSLATION_MODEL)
    assert err.value.kind == ERROR_SERVICE
    assert requested == ["https://dhruva-api.bhashini.gov.in/services/inference/pipeline"]      # the second URL was never requested


async def test_the_body_is_read_at_most_the_cap_plus_one_byte():
    assert bhashini.MAX_RESPONSE_BYTES == 5 * 1024 * 1024
    chunk = 1024 * 1024
    yielded = []

    class Endless(httpx.AsyncByteStream):
        async def __aiter__(self):
            for n in range(100):
                yielded.append(n)
                yield b"x" * chunk

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=Endless())

    p = BhashiniProvider(make_settings(BHASHINI_TOKEN=TOKEN, BHASHINI_MAX_RETRIES=3), transport=httpx.MockTransport(handler))
    with pytest.raises(ProviderError) as err:
        await p.translate(["a"], "kn", "en", TRANSLATION_MODEL)
    assert len(yielded) == 6                           # five chunks fill the cap, the sixth shows it is exceeded; the rest is not read
    assert err.value.kind == ERROR_SERVICE
    assert "larger than" in str(err.value) and "xxx" not in str(err.value)


async def test_a_response_over_five_megabytes_is_not_retried():
    script = Script([(200, b"x" * (bhashini.MAX_RESPONSE_BYTES + 1))])
    with pytest.raises(ProviderError, match="larger than") as err:
        await provider(script, BHASHINI_MAX_RETRIES=3).translate(["a"], "kn", "en", TRANSLATION_MODEL)
    assert len(script.requests) == 1 and err.value.kind == ERROR_SERVICE


async def test_a_response_of_exactly_five_megabytes_is_not_refused_for_its_size():
    script = Script([(200, b" " * bhashini.MAX_RESPONSE_BYTES)])
    with pytest.raises(ProviderError) as err:          # blank is not JSON: retried as malformed, not "too large"
        await provider(script, BHASHINI_MAX_RETRIES=0).translate(["a"], "kn", "en", TRANSLATION_MODEL)
    assert "larger than" not in str(err.value) and "malformed JSON" in str(err.value)


async def test_aclose_closes_the_client():
    p = provider(Script())
    await p.aclose()
    with pytest.raises(ProviderError):                 # a closed client cannot send: reported by class only
        await p.translate(["a"], "kn", "en", TRANSLATION_MODEL)
