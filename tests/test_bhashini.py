"""BhashiniProvider against an httpx MockTransport: no network, no real token. Texts are made-up words."""
from __future__ import annotations

import json
import logging

import httpx
import pytest
from pydantic import SecretStr

from tests.conftest import make_settings
from tests.helpers_core import HI, KN, TRANSLATION_MODEL, TRANSLITERATION_MODEL, Script, ok_body
from tests.helpers_detect import (
    DETECTION_MODEL,
    IIIT_DETECTION_MODEL,
    NATIVE_KN,
    ROMAN_KN,
    TLD_MODEL,
    detection_body,
    guess,
    two_step_body,
)
from translation_service.errors import ERROR_AUTH, ERROR_BAD_REQUEST, ERROR_QUOTA, ERROR_SERVICE, ProviderError
from translation_service.providers import bhashini
from translation_service.providers.base import Detector, Prediction, Provider, Task, TransliterateTranslator, TwoStepText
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


# ================================================================================================================ detection
DETECT, IIIT, TLD = DETECTION_MODEL, IIIT_DETECTION_MODEL, TLD_MODEL


def detecting(*per_text, **settings) -> tuple[BhashiniProvider, Script]:
    """A provider whose every answer is the detection answer for `per_text` (one list of guesses per text)."""
    script = Script([(200, detection_body(per_text))])
    return provider(script, **settings), script


async def test_detect_request_format():
    p, script = detecting([guess()], [guess("hi", 0.8, "Deva")])
    await p.detect([ROMAN_KN, HI], DETECT, 1)
    payload, headers = script.requests[0]
    assert payload == {
        "pipelineTasks": [{"taskType": "txt-lang-detection", "config": {"serviceId": DETECT}}],
        "inputData": {"input": [{"source": ROMAN_KN}, {"source": HI}]},
    }
    assert headers["Authorization"] == TOKEN
    assert headers["content-type"] == "application/json"


async def test_detect_returns_the_guesses_in_order_of_the_texts():
    p, _ = detecting([guess("kn", 0.9, "Knda")], [guess("hi", 0.8, "Deva")])
    out = await p.detect(["a", "b"], DETECT, 1)
    assert out == [[Prediction("kn", "Knda", 0.9)], [Prediction("hi", "Deva", 0.8)]]


async def test_detect_sorts_best_first_and_cuts_to_top_k():
    guesses = [guess("en", 0.1, "Latn"), guess("hi", 0.5, "Deva"), guess("kn", 0.7, "Knda"), guess("ta", 0.2, "Taml")]
    p, _ = detecting(guesses)
    assert [g.language for g in (await p.detect(["a"], DETECT, 5))[0]] == ["kn", "hi", "ta", "en"]
    assert [g.language for g in (await p.detect(["a"], DETECT, 2))[0]] == ["kn", "hi"]
    assert [g.language for g in (await p.detect(["a"], DETECT, 1))[0]] == ["kn"]


async def test_detect_keeps_the_order_of_guesses_with_equal_scores():
    p, _ = detecting([guess("en", 0.5), guess("hi", 0.5), guess("kn", 0.5)])
    assert [g.language for g in (await p.detect(["a"], DETECT, 3))[0]] == ["en", "hi", "kn"]


async def test_detect_lower_cases_and_trims_the_language_code():
    p, _ = detecting([guess(" KN ", 0.9), guess("Hi", 0.1)])
    assert [g.language for g in (await p.detect(["a"], DETECT, 2))[0]] == ["kn", "hi"]


@pytest.mark.parametrize("model, score, expected", [
    (DETECT, 0.9, 0.9), (DETECT, 1, 1.0), (DETECT, 0, 0.0), (DETECT, 0.99996, 1.0), (DETECT, 0.123456, 0.1235),
    (DETECT, 1.00005, 1.0),                                      # the AI4Bharat model really answers a hair above 1
    (DETECT, 1.001, 1.0), (DETECT, 1.002, None), (DETECT, 1.5, None), (DETECT, 85.0, None), (DETECT, -0.1, None),
    (IIIT, 0.5, 0.5), (IIIT, 1.5, None), (IIIT, 50, None),
    (TLD, 0.9997, 0.9997), (TLD, 100.0, 1.0), (TLD, 85.0, 0.85), (TLD, 1.5, 0.015), (TLD, 1.0, 1.0), (TLD, 1.0005, 1.0),
    (TLD, 1.002, 0.01), (TLD, 150, None), (TLD, 100.5, None), (TLD, -3, None), (TLD, 0, 0.0),
])
async def test_detect_scores_are_read_on_the_scale_of_the_model(model, score, expected):
    p, _ = detecting([guess("kn", score)])
    (found,) = await p.detect(["a"], model, 1)
    assert [g.confidence for g in found] == ([] if expected is None else [expected])


@pytest.mark.parametrize("score", [True, False, "0.9", None, float("nan"), float("inf"), [0.9], {"v": 0.9}])
async def test_detect_drops_a_guess_whose_score_is_not_a_number(score):
    guesses = {"langCode": "kn"} if score is None else {"langCode": "kn", "langScore": score}
    p, _ = detecting([guesses, guess("hi", 0.4, "Deva")])
    (found,) = await p.detect(["a"], DETECT, 5)
    assert [g.language for g in found] == ["hi"]


@pytest.mark.parametrize("code", [None, 5, "", "   ", ["kn"], "x" * 36])
async def test_detect_drops_a_guess_whose_code_is_not_usable(code):
    p, _ = detecting([{"langCode": code, "langScore": 0.9}, guess("hi", 0.4, "Deva")])
    (found,) = await p.detect(["a"], DETECT, 5)
    assert [g.language for g in found] == ["hi"]


async def test_detect_accepts_a_code_of_the_longest_allowed_length():
    p, _ = detecting([guess("x" * 35, 0.5)])
    assert len((await p.detect(["a"], DETECT, 1))[0][0].language) == 35


async def test_detect_with_nothing_usable_gives_an_empty_list_not_an_error():
    p, _ = detecting([{"langCode": "", "langScore": 0.9}, {"langCode": "kn", "langScore": "high"}, "not a dict", 7, None], [])
    assert await p.detect(["a", "b"], DETECT, 3) == [[], []]


async def test_detect_takes_the_script_of_the_provider_when_it_gives_one():
    p, _ = detecting([guess("kn", 0.9, "Latn")])
    assert (await p.detect([NATIVE_KN], DETECT, 1))[0][0].script == "Latn"       # the provider's word wins over the letters


@pytest.mark.parametrize("script", [None, "", "   ", 5, ["Knda"]])
async def test_detect_guesses_the_script_from_the_letters_when_the_provider_gives_none(script):
    p, _ = detecting([{"langCode": "kn", "langScore": 0.9, "scriptCode": script}], [{"langCode": "kn", "langScore": 0.9}],
                     [{"langCode": "kn", "langScore": 0.9}], [{"langCode": "kn", "langScore": 0.9}])
    out = await p.detect([NATIVE_KN, ROMAN_KN, HI, "12345"], DETECT, 1)
    assert [found[0].script for found in out] == ["Knda", "Latn", "Deva", None]


async def test_detect_trims_the_script_of_the_provider():
    p, _ = detecting([guess("kn", 0.9, " Knda ")])
    assert (await p.detect(["a"], DETECT, 1))[0][0].script == "Knda"


async def test_detect_with_a_model_outside_the_allow_list_is_a_bad_request_without_a_call():
    p, script = detecting([guess()])
    with pytest.raises(ProviderError) as err:
        await p.detect(["a"], "someone/elses-model", 1)
    assert err.value.kind == ERROR_BAD_REQUEST and "someone/elses-model" not in str(err.value)
    assert script.requests == []


async def test_a_translation_model_is_not_a_detection_model():
    p, script = detecting([guess()])
    with pytest.raises(ProviderError) as err:
        await p.detect(["a"], TRANSLATION_MODEL, 1)
    assert err.value.kind == ERROR_BAD_REQUEST and script.requests == []


async def test_the_detection_models_come_from_the_settings():
    p, script = detecting([guess()], BHASHINI_DETECTION_MODELS="vendor/only-one")
    assert p.detection_models() == ("vendor/only-one",)
    with pytest.raises(ProviderError):
        await p.detect(["a"], DETECT, 1)
    assert script.requests == []
    assert (await p.detect(["a"], "vendor/only-one", 1))[0][0].language == "kn"
    assert script.requests[0][0]["pipelineTasks"][0]["config"]["serviceId"] == "vendor/only-one"


def test_the_default_detection_models_are_the_three_documented_ones_recommended_first():
    p, _ = detecting()
    assert p.detection_models() == (IIIT, DETECT, TLD)           # the recommended model first


async def test_detect_with_no_texts_makes_no_call():
    p, script = detecting()
    assert await p.detect([], DETECT, 1) == []
    assert await p.detect([], "not-allowed", 1) == []
    assert script.requests == []


async def test_detect_texts_must_be_strings():
    p, script = detecting([guess()])
    with pytest.raises(ValueError, match="strings"):
        await p.detect([5], DETECT, 1)  # type: ignore[list-item]
    assert script.requests == []


@pytest.mark.parametrize("top_k", [0, -1, 101])
async def test_detect_top_k_outside_the_range_is_refused_without_a_call(top_k):
    p, script = detecting([guess()])
    with pytest.raises(ValueError, match="top_k"):
        await p.detect(["a"], DETECT, top_k)
    assert script.requests == []


async def test_detect_batches_are_split_and_joined_in_order():
    texts = [f"t{n}" for n in range(7)]

    def handler(request: httpx.Request) -> httpx.Response:
        sources = [entry["source"] for entry in json.loads(request.content)["inputData"]["input"]]
        return httpx.Response(200, content=detection_body([[guess(f"l-{source}", 0.5)] for source in sources]))

    p = BhashiniProvider(make_settings(BHASHINI_TOKEN=TOKEN, BHASHINI_MAX_BATCH_SIZE=3), transport=httpx.MockTransport(handler))
    out = await p.detect(texts, DETECT, 1)
    assert [found[0].language for found in out] == [f"l-t{n}" for n in range(7)]
    assert p.detect_batch_size == 3


async def test_detect_batches_are_counted_by_the_batch_size_setting():
    script = Script([(200, detection_body([[guess()]] * 3)), (200, detection_body([[guess()]] * 3)), (200, detection_body([[guess()]]))])
    out = await provider(script, BHASHINI_MAX_BATCH_SIZE=3).detect([f"t{n}" for n in range(7)], DETECT, 1)
    assert len(out) == 7
    assert [len(payload["inputData"]["input"]) for payload, _ in script.requests] == [3, 3, 1]


async def test_a_wrong_number_of_detections_is_a_service_error_without_a_retry():
    script = Script([(200, detection_body([[guess()]]))])
    with pytest.raises(ProviderError) as err:
        await provider(script, BHASHINI_MAX_RETRIES=2).detect(["a", "b"], DETECT, 1)
    assert err.value.kind == ERROR_SERVICE and "asked for 2 outputs, got 1" in str(err.value)
    assert len(script.requests) == 1


@pytest.mark.parametrize("payload", [
    {}, {"pipelineResponse": []}, {"pipelineResponse": "x"}, {"pipelineResponse": [{}]}, {"pipelineResponse": [{"output": "x"}]},
    {"pipelineResponse": [{"output": [{"source": "a"}]}]},                                    # no langPrediction
    {"pipelineResponse": [{"output": [{"langPrediction": "kn"}]}]},                           # not a list
    {"pipelineResponse": [{"output": ["kn"]}]}, {"pipelineResponse": [{"output": [None]}]}, [],
])
async def test_detect_with_a_wrong_response_shape_is_a_service_error_without_a_retry(payload):
    script = Script([(200, json.dumps(payload).encode())])
    with pytest.raises(ProviderError) as err:
        await provider(script, BHASHINI_MAX_RETRIES=2).detect(["a"], DETECT, 1)
    assert err.value.kind == ERROR_SERVICE
    assert len(script.requests) == 1


@pytest.mark.parametrize("failure", [
    (503, b""), (500, b"oops"), (429, b""), (408, b""), TimeoutError("slow"), httpx.ConnectError("refused")])
async def test_detect_retries_like_translate_then_succeeds(failure):
    script = Script([failure, (200, detection_body([[guess()]]))])
    out = await provider(script, BHASHINI_MAX_RETRIES=2).detect(["a"], DETECT, 1)
    assert out[0][0].language == "kn" and len(script.requests) == 2


async def test_detect_retries_are_bounded_and_the_error_is_safe():
    script = Script([(503, b"")])
    with pytest.raises(ProviderError) as err:
        await provider(script, BHASHINI_MAX_RETRIES=2).detect([ROMAN_KN], DETECT, 1)
    assert len(script.requests) == 3
    assert err.value.kind == ERROR_SERVICE and str(err.value) == "HTTP 503 (gave up after 3 attempt(s))"
    assert ROMAN_KN not in str(err.value)


async def test_detect_malformed_json_is_retried_then_fails():
    script = Script([(200, b"{not json")])
    with pytest.raises(ProviderError) as err:
        await provider(script, BHASHINI_MAX_RETRIES=1).detect(["a"], DETECT, 1)
    assert len(script.requests) == 2 and err.value.kind == ERROR_SERVICE


@pytest.mark.parametrize("status, kind", [(401, ERROR_AUTH), (403, ERROR_AUTH), (400, ERROR_BAD_REQUEST), (422, ERROR_BAD_REQUEST),
                                          (404, ERROR_SERVICE), (413, ERROR_SERVICE)])
async def test_detect_client_errors_are_not_retried_and_carry_their_kind(status, kind):
    script = Script([(status, f"{TOKEN} {ROMAN_KN}".encode())])
    with pytest.raises(ProviderError) as err:
        await provider(script, BHASHINI_MAX_RETRIES=2).detect([ROMAN_KN], DETECT, 1)
    assert err.value.kind == kind and len(script.requests) == 1
    assert TOKEN not in str(err.value) and ROMAN_KN not in str(err.value)


async def test_a_rate_limit_that_lasts_is_a_quota_error_for_detection_too():
    script = Script([(429, b"")])
    with pytest.raises(ProviderError) as err:
        await provider(script, BHASHINI_MAX_RETRIES=1).detect(["a"], DETECT, 1)
    assert err.value.kind == ERROR_QUOTA and len(script.requests) == 2


async def test_detect_retry_log_names_the_task_and_has_no_text(caplog):
    script = Script([(503, b""), (200, detection_body([[guess()]]))])
    with caplog.at_level(logging.WARNING, logger="translation_service.providers.bhashini"):
        await provider(script, BHASHINI_MAX_RETRIES=1).detect([ROMAN_KN], DETECT, 1)
    assert "txt-lang-detection" in caplog.text and ROMAN_KN not in caplog.text and TOKEN not in caplog.text


def test_the_adapter_has_the_optional_capabilities():
    p, _ = detecting()
    assert isinstance(p, Detector) and isinstance(p, TransliterateTranslator) and isinstance(p, Provider)


# ================================================================================================ transliterate then translate
async def roman(texts, *, spelled=None, translated=None, source="kn", target="en", model=TRANSLATION_MODEL, spelling=TRANSLITERATION_MODEL,
                script=None, **settings):
    spelled = spelled if spelled is not None else [f"N:{t}" for t in texts]
    translated = translated if translated is not None else [f"E:{t}" for t in texts]
    script = script if script is not None else Script([(200, two_step_body(spelled, translated))])
    out = await provider(script, **settings).transliterate_translate(texts, source, target, model, spelling)
    return out, script


async def test_transliterate_translate_request_has_exactly_the_two_tasks():
    out, script = await roman([ROMAN_KN, "mysuru"])
    payload, headers = script.requests[0]
    assert payload == {
        "pipelineTasks": [
            {"taskType": "transliteration", "config": {
                "language": {"sourceLanguage": "en", "targetLanguage": "kn"}, "serviceId": TRANSLITERATION_MODEL}},
            {"taskType": "translation", "config": {
                "language": {"sourceLanguage": "kn", "targetLanguage": "en"}, "serviceId": TRANSLATION_MODEL}},
        ],
        "inputData": {"input": [{"source": ROMAN_KN}, {"source": "mysuru"}]},
    }
    assert headers["Authorization"] == TOKEN
    assert out == [TwoStepText(f"N:{ROMAN_KN}", f"E:{ROMAN_KN}"), TwoStepText("N:mysuru", "E:mysuru")]
    assert len(script.requests) == 1                 # one call for both steps


async def test_transliterate_translate_to_another_target_language():
    _, script = await roman(["a"], source="kn", target="hi")
    tasks = script.requests[0][0]["pipelineTasks"]
    assert tasks[0]["config"]["language"] == {"sourceLanguage": "en", "targetLanguage": "kn"}
    assert tasks[1]["config"]["language"] == {"sourceLanguage": "kn", "targetLanguage": "hi"}


async def test_the_first_candidate_of_a_list_target_is_the_spelling():
    out, _ = await roman(["a", "b"], spelled=[["first", "second"], "single"], translated=["t1", ["t2", "t3"]])
    assert out == [TwoStepText("first", "t1"), TwoStepText("single", "t2")]


async def test_transliterate_translate_keeps_the_order_across_batches():
    texts = [f"t{n}" for n in range(7)]
    script = Script([(200, two_step_body([f"N{n}" for n in range(3)], [f"E{n}" for n in range(3)])),
                     (200, two_step_body([f"N{n}" for n in range(3, 6)], [f"E{n}" for n in range(3, 6)])),
                     (200, two_step_body(["N6"], ["E6"]))])
    out, _ = await roman(texts, script=script, BHASHINI_MAX_BATCH_SIZE=3)
    assert [(o.transliterated, o.translated) for o in out] == [(f"N{n}", f"E{n}") for n in range(7)]
    assert [len(payload["inputData"]["input"]) for payload, _ in script.requests] == [3, 3, 1]
    assert [[e["source"] for e in payload["inputData"]["input"]] for payload, _ in script.requests] == [
        ["t0", "t1", "t2"], ["t3", "t4", "t5"], ["t6"]]


async def test_transliterate_translate_with_no_texts_makes_no_call():
    out, script = await roman([])
    assert out == [] and script.requests == []


async def test_transliterate_translate_texts_must_be_strings():
    with pytest.raises(ValueError, match="strings"):
        await roman([5])  # type: ignore[list-item]


@pytest.mark.parametrize("changes", [
    {"model": "someone/elses-model"},
    {"spelling": "someone/elses-model"},
    {"model": TRANSLITERATION_MODEL},                      # a transliteration model is not a translation model
    {"spelling": TRANSLATION_MODEL},
    {"source": "ur"},                                      # Indic-trans-v4 has no Urdu
    {"target": "ur"},
    {"source": "kn", "target": "kn"},
    {"source": "en"},                                      # the spelling goes from en to the source: en->en is no pair
])
async def test_transliterate_translate_refuses_a_bad_model_or_pair_without_a_call(changes):
    script = Script([(200, two_step_body(["n"], ["e"]))])
    with pytest.raises(ProviderError) as err:
        await roman(["a"], script=script, **changes)
    assert err.value.kind == ERROR_BAD_REQUEST
    assert "someone/elses-model" not in str(err.value)
    assert script.requests == []


async def test_each_step_is_checked_against_the_language_table_of_its_own_model():
    only_hindi_first = "bhashini/iiith/nmt-all"          # translates ur, which Indic-trans-v4 does not; the spelling model has ur
    out, script = await roman(["a"], model=only_hindi_first, source="ur", target="en")
    assert out[0].translated == "E:a"
    assert script.requests[0][0]["pipelineTasks"][1]["config"] == {
        "language": {"sourceLanguage": "ur", "targetLanguage": "en"}, "serviceId": only_hindi_first}


@pytest.mark.parametrize("payload", [
    {}, {"pipelineResponse": []}, {"pipelineResponse": "x"}, [],
    {"pipelineResponse": [{"output": [{"target": "n"}]}]},                                          # one step only
    {"pipelineResponse": [{"output": [{"target": "n"}]}, {"output": [{"target": "e"}]}, {"output": []}]},   # three steps
    {"pipelineResponse": [{"output": "x"}, {"output": [{"target": "e"}]}]},
    {"pipelineResponse": [{"output": [{"target": "n"}]}, {}]},
    {"pipelineResponse": [{"output": [{"target": "n"}]}, {"output": [{"target": 5}]}]},
    {"pipelineResponse": [{"output": [{"target": "n"}]}, {"output": ["e"]}]},
])
async def test_transliterate_translate_with_a_wrong_response_shape_is_a_service_error_without_a_retry(payload):
    script = Script([(200, json.dumps(payload).encode())])
    with pytest.raises(ProviderError) as err:
        await roman(["a"], script=script, BHASHINI_MAX_RETRIES=2)
    assert err.value.kind == ERROR_SERVICE and len(script.requests) == 1


async def test_a_wrong_output_count_in_either_step_is_a_service_error():
    for spelled, translated in ((["n1"], ["e1", "e2"]), (["n1", "n2"], ["e1"]), (["n1", "n2", "n3"], ["e1", "e2", "e3"])):
        script = Script([(200, two_step_body(spelled, translated))])
        with pytest.raises(ProviderError) as err:
            await roman(["a", "b"], script=script)
        assert err.value.kind == ERROR_SERVICE and "asked for 2 outputs" in str(err.value) and len(script.requests) == 1


@pytest.mark.parametrize("failure", [(503, b""), (500, b"oops"), (429, b""), TimeoutError("slow"), httpx.ConnectError("refused")])
async def test_transliterate_translate_retries_like_translate_then_succeeds(failure):
    script = Script([failure, (200, two_step_body(["n"], ["e"]))])
    out, _ = await roman(["a"], script=script, BHASHINI_MAX_RETRIES=2)
    assert out == [TwoStepText("n", "e")] and len(script.requests) == 2


async def test_transliterate_translate_retries_are_bounded_and_the_error_is_safe():
    script = Script([(503, b"")])
    with pytest.raises(ProviderError) as err:
        await roman([ROMAN_KN], script=script, BHASHINI_MAX_RETRIES=2)
    assert len(script.requests) == 3 and str(err.value) == "HTTP 503 (gave up after 3 attempt(s))"
    assert ROMAN_KN not in str(err.value)


@pytest.mark.parametrize("status, kind", [(401, ERROR_AUTH), (400, ERROR_BAD_REQUEST), (422, ERROR_BAD_REQUEST), (404, ERROR_SERVICE)])
async def test_transliterate_translate_client_errors_are_not_retried_and_carry_their_kind(status, kind):
    script = Script([(status, f"{TOKEN} {ROMAN_KN}".encode())])
    with pytest.raises(ProviderError) as err:
        await roman([ROMAN_KN], script=script, BHASHINI_MAX_RETRIES=2)
    assert err.value.kind == kind and len(script.requests) == 1
    assert TOKEN not in str(err.value) and ROMAN_KN not in str(err.value)


async def test_transliterate_translate_retry_log_names_the_translation_step_and_has_no_text(caplog):
    script = Script([(503, b""), (200, two_step_body(["n"], ["e"]))])
    with caplog.at_level(logging.WARNING, logger="translation_service.providers.bhashini"):
        await roman([ROMAN_KN], script=script, BHASHINI_MAX_RETRIES=1)
    assert "retry 1 of 1" in caplog.text and ROMAN_KN not in caplog.text and TOKEN not in caplog.text


async def test_the_translate_retry_log_is_unchanged(caplog):
    script = Script([(503, b""), (200, ok_body(["done"]))])
    with caplog.at_level(logging.WARNING, logger="translation_service.providers.bhashini"):
        await provider(script, BHASHINI_MAX_RETRIES=1).translate(["a"], "kn", "en", TRANSLATION_MODEL)
    assert "bhashini translation: HTTP 503, retry 1 of 1" in caplog.text


# ============================================================================================ review findings (PR 2)
@pytest.mark.parametrize("score", [10**400, -(10**400)])
async def test_detect_drops_a_guess_whose_score_is_an_integer_too_big_for_a_float(score):
    """float(10**400) raises OverflowError: that guess is dropped and the usable one survives, the batch does not fail."""
    p, _ = detecting([{"langCode": "kn", "langScore": score}, guess("hi", 0.4, "Deva")])
    (found,) = await p.detect(["a"], DETECT, 5)
    assert [g.language for g in found] == ["hi"]


@pytest.mark.parametrize("field", ["langCode", "scriptCode"])
async def test_detect_drops_a_guess_with_a_lone_surrogate_in_the_code_or_the_script(field):
    bad = {"langCode": "kn", "langScore": 0.9, "scriptCode": "Knda"}
    bad[field] = "\ud800"
    p, _ = detecting([bad, guess("hi", 0.4, "Deva")], [bad])
    first, second = await p.detect(["a", "b"], DETECT, 5)
    assert [g.language for g in first] == ["hi"] and second == []
    for found in (first, second):
        for item in found:
            item.language.encode("utf-8")
            if item.script is not None:
                item.script.encode("utf-8")


@pytest.mark.parametrize("empty", [[], None])
async def test_transliterate_translate_one_item_without_a_candidate_fails_alone(empty):
    """An empty candidate list (or no target) for one item gives an empty text for that item only; its neighbours keep their results."""
    body = two_step_body(["N0", empty, "N2"], ["E0", "E1", "E2"])
    out, _ = await roman(["a", "b", "c"], script=Script([(200, body)]))
    assert [(o.transliterated, o.translated) for o in out] == [("N0", "E0"), ("", "E1"), ("N2", "E2")]


async def test_transliterate_translate_a_target_that_is_not_text_still_fails_the_batch():
    body = two_step_body(["N0", 5], ["E0", "E1"])
    with pytest.raises(ProviderError):
        await roman(["a", "b"], script=Script([(200, body)]))
