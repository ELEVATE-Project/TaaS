"""GoogleProvider: request shape, order, batching, error mapping, retries, language mapping, safety of messages."""
from __future__ import annotations

import pytest
from google.api_core import exceptions as gexc
from google.auth import exceptions as auth_exc

from tests.conftest import make_settings
from tests.helpers_google import FakeClient, SleepRecorder, echo_upper, synthetic_key_file
from translation_service.providers import google as google_module
from translation_service.providers.base import Detector, Prediction, Provider, ProviderError, Task, TransliterateTranslator
from translation_service.providers.google import (
    GOOGLE_LANGUAGE_CODES,
    MAX_CHARS_PER_CALL,
    GoogleProvider,
    split_batches,
)

SECRET_TEXT = "text-that-must-not-leak-1234"


def build(client: FakeClient | None = None, **overrides) -> tuple[GoogleProvider, FakeClient]:
    client = client if client is not None else FakeClient()
    values = dict(
        ALLOWED_PROVIDERS="bhashini,google", GOOGLE_PROJECT_ID="proj-1", GOOGLE_LOCATION="global",
        GOOGLE_APPLICATION_CREDENTIALS=__file__, PROVIDER_RETRY_BACKOFF_SECONDS=0.5,
    )
    values.update(overrides)
    return GoogleProvider(make_settings(**values), client=client), client


@pytest.fixture
def sleeps(monkeypatch) -> SleepRecorder:
    recorder = SleepRecorder()
    monkeypatch.setattr(google_module, "_backoff_sleep", recorder)
    return recorder


# ---------------------------------------------------------------- request shape and order
async def test_request_shape():
    provider, client = build()
    out = await provider.translate(["one", "two"], "kn", "en", "general/nmt")
    assert out == ["T:one", "T:two"]
    assert client.calls == [{
        "parent": "projects/proj-1/locations/global",
        "contents": ["one", "two"],
        "mime_type": "text/plain",
        "source_language_code": "kn",
        "target_language_code": "en",
        "model": "projects/proj-1/locations/global/models/general/nmt",
        "timeout": 60.0,
        "retry": None,
    }]


async def test_location_timeout_and_model_come_from_the_settings():
    provider, client = build(
        GOOGLE_LOCATION="us-central1", GOOGLE_TIMEOUT_SECONDS=7.5, GOOGLE_TRANSLATION_MODELS="general/nmt,general/translation-llm")
    await provider.translate(["x"], "en", "hi", "general/translation-llm")
    call = client.calls[0]
    assert call["parent"] == "projects/proj-1/locations/us-central1"
    assert call["model"] == "projects/proj-1/locations/us-central1/models/general/translation-llm"
    assert call["timeout"] == 7.5


async def test_google_language_codes_are_sent():
    provider, client = build()
    await provider.translate(["x"], "mni", "en", "general/nmt")
    assert client.calls[0]["source_language_code"] == "mni-Mtei"
    await provider.translate(["x"], "en", "mni", "general/nmt")
    assert client.calls[1]["target_language_code"] == "mni-Mtei"


async def test_library_retry_is_off_so_attempts_are_ours():
    provider, client = build()
    await provider.translate(["x"], "kn", "en", "general/nmt")
    assert client.calls[0]["retry"] is None


async def test_order_is_kept_with_many_texts():
    provider, client = build(GOOGLE_MAX_BATCH_SIZE=3)
    texts = [f"t{i}" for i in range(10)]
    out = await provider.translate(texts, "kn", "en", "general/nmt")
    assert out == [f"T:t{i}" for i in range(10)]


async def test_empty_input_makes_no_call():
    provider, client = build()
    assert await provider.translate([], "kn", "en", "general/nmt") == []
    assert client.calls == []


async def test_empty_text_and_unicode_pass_through_unchanged():
    provider, client = build()
    out = await provider.translate(["", "ವ್ಯವಸಾಯ"], "kn", "en", "general/nmt")
    assert client.calls[0]["contents"] == ["", "ವ್ಯವಸಾಯ"]
    assert out == ["T:", "T:ವ್ಯವಸಾಯ"]


# ---------------------------------------------------------------- batching
async def test_batches_by_count():
    provider, client = build(GOOGLE_MAX_BATCH_SIZE=4)
    await provider.translate([f"t{i}" for i in range(10)], "kn", "en", "general/nmt")
    assert [len(call["contents"]) for call in client.calls] == [4, 4, 2]


async def test_batches_by_characters():
    provider, client = build(GOOGLE_MAX_BATCH_SIZE=50)
    texts = ["a" * 5000] * 12   # 60,000 characters: five per call (25,000), then five, then two
    out = await provider.translate(texts, "kn", "en", "general/nmt")
    assert [len(call["contents"]) for call in client.calls] == [5, 5, 2]
    assert all(sum(len(t) for t in call["contents"]) <= MAX_CHARS_PER_CALL for call in client.calls)
    assert out == ["T:" + "a" * 5000] * 12


def test_split_batches_exact_limit_fits_and_one_more_does_not():
    assert split_batches(["a" * 100, "b" * 100], max_items=10, max_chars=200) == [["a" * 100, "b" * 100]]
    assert split_batches(["a" * 100, "b" * 101], max_items=10, max_chars=200) == [["a" * 100], ["b" * 101]]


def test_split_batches_oversized_text_gets_its_own_batch_and_order_holds():
    batches = split_batches(["s", "L" * 30, "t"], max_items=10, max_chars=20)
    assert batches == [["s"], ["L" * 30], ["t"]]


def test_split_batches_counts_code_points_not_bytes():
    kannada = "ವ" * 100   # 300 bytes in UTF-8, 100 code points
    assert split_batches([kannada, kannada], max_items=10, max_chars=200) == [[kannada, kannada]]


def test_split_batches_empty():
    assert split_batches([], max_items=5) == []


# ---------------------------------------------------------------- output verification
@pytest.mark.parametrize("returned", [["only-one"], ["a", "b", "c"], []])
async def test_wrong_output_count_is_a_service_error(returned):
    provider, _ = build(FakeClient(script=[returned]))
    with pytest.raises(ProviderError) as info:
        await provider.translate(["x", "y"], "kn", "en", "general/nmt")
    assert info.value.kind == "service"


async def test_wrong_count_in_a_later_batch_fails_the_whole_call():
    provider, _ = build(FakeClient(script=[["T:a", "T:b"], ["T:c"]]), GOOGLE_MAX_BATCH_SIZE=2)
    with pytest.raises(ProviderError) as info:
        await provider.translate(["a", "b", "c", "d"], "kn", "en", "general/nmt")
    assert info.value.kind == "service"


async def test_wrong_count_is_not_retried():
    provider, client = build(FakeClient(script=[["only-one"]]))
    with pytest.raises(ProviderError):
        await provider.translate(["x", "y"], "kn", "en", "general/nmt")
    assert len(client.calls) == 1


# ---------------------------------------------------------------- error mapping
@pytest.mark.parametrize("exc", [
    gexc.InvalidArgument("m"), gexc.FailedPrecondition("m"), ValueError("m"), UnicodeEncodeError("utf-8", "x", 0, 1, "m"),
])
async def test_bad_request_classes_are_not_retried(exc, sleeps):
    provider, client = build(FakeClient(script=[exc]))
    with pytest.raises(ProviderError) as info:
        await provider.translate(["x"], "kn", "en", "general/nmt")
    assert info.value.kind == "bad_request"
    assert len(client.calls) == 1
    assert sleeps.delays == []


async def test_not_found_means_wrong_configuration_and_is_service_without_retry(sleeps):
    provider, client = build(FakeClient(script=[gexc.NotFound("m")]))
    with pytest.raises(ProviderError) as info:
        await provider.translate(["x"], "kn", "en", "general/nmt")
    assert info.value.kind == "service"
    assert "NotFound" in info.value.message
    assert len(client.calls) == 1
    assert sleeps.delays == []


async def test_a_lone_surrogate_is_bad_request_so_core_can_isolate_the_text(sleeps):
    """The real proto builder refuses such a text with UnicodeEncodeError, a ValueError: only that text may fail, not the chunk."""
    with pytest.raises(UnicodeEncodeError):
        google_module.translate_v3.TranslateTextRequest(contents=["a\ud800b"])

    def refuse_surrogates(kwargs):
        google_module.translate_v3.TranslateTextRequest(contents=kwargs["contents"])
        return echo_upper(kwargs["contents"])

    provider, client = build(FakeClient(script=[refuse_surrogates]))
    with pytest.raises(ProviderError) as info:
        await provider.translate(["fine", "a\ud800b"], "kn", "en", "general/nmt")
    assert info.value.kind == "bad_request"
    assert info.value.message == "Google translation failed (UnicodeEncodeError)"
    assert len(client.calls) == 1
    assert sleeps.delays == []
    assert await provider.translate(["fine"], "kn", "en", "general/nmt") == ["T:fine"]


async def test_a_retryable_refresh_error_is_retried_then_service(sleeps):
    exc = auth_exc.RefreshError("m", retryable=True)
    provider, client = build(FakeClient(script=[exc] * 4))
    with pytest.raises(ProviderError) as info:
        await provider.translate(["x"], "kn", "en", "general/nmt")
    assert info.value.kind == "service"
    assert len(client.calls) == 4
    assert sleeps.delays == [0.5, 1.0, 2.0]


async def test_a_retryable_refresh_error_can_recover(sleeps):
    provider, client = build(FakeClient(script=[auth_exc.RefreshError("m", retryable=True)]))
    assert await provider.translate(["x"], "kn", "en", "general/nmt") == ["T:x"]
    assert len(client.calls) == 2
    assert sleeps.delays == [0.5]


async def test_a_non_retryable_refresh_error_stays_auth(sleeps):
    provider, client = build(FakeClient(script=[auth_exc.RefreshError("m", retryable=False)]))
    with pytest.raises(ProviderError) as info:
        await provider.translate(["x"], "kn", "en", "general/nmt")
    assert info.value.kind == "auth"
    assert len(client.calls) == 1


@pytest.mark.parametrize("exc", [gexc.PermissionDenied("m"), gexc.Unauthenticated("m"), auth_exc.RefreshError("m")])
async def test_auth_classes_are_not_retried(exc, sleeps):
    provider, client = build(FakeClient(script=[exc]))
    with pytest.raises(ProviderError) as info:
        await provider.translate(["x"], "kn", "en", "general/nmt")
    assert info.value.kind == "auth"
    assert len(client.calls) == 1
    assert sleeps.delays == []


@pytest.mark.parametrize("exc_class", [
    gexc.ServiceUnavailable, gexc.DeadlineExceeded, gexc.InternalServerError, gexc.GatewayTimeout, gexc.Aborted, gexc.Unknown,
])
async def test_transient_classes_are_retried_then_service(exc_class, sleeps):
    provider, client = build(FakeClient(script=[exc_class("m")] * 4))
    with pytest.raises(ProviderError) as info:
        await provider.translate(["x"], "kn", "en", "general/nmt")
    assert info.value.kind == "service"
    assert len(client.calls) == 4          # one attempt and GOOGLE_MAX_RETRIES (3) retries
    assert sleeps.delays == [0.5, 1.0, 2.0]


@pytest.mark.parametrize("exc", [
    ConnectionResetError("m"), TimeoutError("m"), OSError("m"), auth_exc.TransportError("m"), gexc.RetryError("m", None),
])
async def test_network_errors_are_retried_then_service(exc, sleeps):
    provider, client = build(FakeClient(script=[exc] * 4))
    with pytest.raises(ProviderError) as info:
        await provider.translate(["x"], "kn", "en", "general/nmt")
    assert info.value.kind == "service"
    assert len(client.calls) == 4
    assert len(sleeps.delays) == 3


@pytest.mark.parametrize("exc_class", [gexc.ResourceExhausted, gexc.TooManyRequests])
async def test_throttling_is_retried_then_quota(exc_class, sleeps):
    provider, client = build(FakeClient(script=[exc_class("m")] * 4))
    with pytest.raises(ProviderError) as info:
        await provider.translate(["x"], "kn", "en", "general/nmt")
    assert info.value.kind == "quota"
    assert len(client.calls) == 4
    assert sleeps.delays == [0.5, 1.0, 2.0]


async def test_recovers_when_a_retry_succeeds(sleeps):
    provider, client = build(FakeClient(script=[gexc.ServiceUnavailable("m"), gexc.ResourceExhausted("m")]))
    out = await provider.translate(["x"], "kn", "en", "general/nmt")
    assert out == ["T:x"]
    assert len(client.calls) == 3
    assert sleeps.delays == [0.5, 1.0]


async def test_retried_call_sends_the_same_request(sleeps):
    provider, client = build(FakeClient(script=[gexc.ServiceUnavailable("m")]))
    await provider.translate(["x", "y"], "kn", "en", "general/nmt")
    assert client.calls[0] == client.calls[1]


async def test_zero_retries_means_one_attempt(sleeps):
    provider, client = build(FakeClient(script=[gexc.ServiceUnavailable("m")]), GOOGLE_MAX_RETRIES=0)
    with pytest.raises(ProviderError) as info:
        await provider.translate(["x"], "kn", "en", "general/nmt")
    assert info.value.kind == "service"
    assert len(client.calls) == 1
    assert sleeps.delays == []


async def test_backoff_follows_the_setting(sleeps):
    provider, _ = build(FakeClient(script=[gexc.ServiceUnavailable("m")] * 3), GOOGLE_MAX_RETRIES=2, PROVIDER_RETRY_BACKOFF_SECONDS=3.0)
    with pytest.raises(ProviderError):
        await provider.translate(["x"], "kn", "en", "general/nmt")
    assert sleeps.delays == [3.0, 6.0]


async def test_retry_budget_is_per_batch(sleeps):
    failures = [gexc.ServiceUnavailable("m")] * 3
    provider, client = build(FakeClient(script=[*failures, echo_upper, *failures, echo_upper]), GOOGLE_MAX_BATCH_SIZE=1)

    out = await provider.translate(["a", "b"], "kn", "en", "general/nmt")

    assert out == ["T:a", "T:b"]
    assert len(client.calls) == 8   # each batch: three failures, then the answer
    assert sleeps.delays == [0.5, 1.0, 2.0] * 2


async def test_failure_of_a_later_batch_fails_the_call(sleeps):
    provider, _ = build(FakeClient(script=[["T:a"], gexc.InvalidArgument("m")]), GOOGLE_MAX_BATCH_SIZE=1)
    with pytest.raises(ProviderError) as info:
        await provider.translate(["a", "b"], "kn", "en", "general/nmt")
    assert info.value.kind == "bad_request"


async def test_unexpected_programming_errors_are_not_swallowed():
    provider, _ = build(FakeClient(script=[KeyError("bug")]))
    with pytest.raises(KeyError):
        await provider.translate(["x"], "kn", "en", "general/nmt")


# ---------------------------------------------------------------- languages and supports
@pytest.mark.parametrize("code", ["kn", "hi", "mr", "te", "or", "ta", "gu", "pa", "ml", "bn", "as", "en", "ne", "sa", "sd", "ur", "si",
                                  "gom", "mai", "doi", "mni"])
def test_mapped_languages_are_supported_from_and_to_english(code):
    provider, _ = build()
    if code != "en":
        assert provider.supports(Task.TRANSLATE, code, "en", "general/nmt")
        assert provider.supports(Task.TRANSLATE, "en", code, "general/nmt")


@pytest.mark.parametrize("code", ["brx", "sat", "ks", "xx", "", "KN", "mni-Mtei"])
def test_unmapped_languages_are_not_supported(code):
    provider, _ = build()
    assert not provider.supports(Task.TRANSLATE, code, "en", "general/nmt")
    assert not provider.supports(Task.TRANSLATE, "en", code, "general/nmt")


def test_same_source_and_target_is_not_supported():
    provider, _ = build()
    assert not provider.supports(Task.TRANSLATE, "kn", "kn", "general/nmt")


def test_model_must_be_in_the_allowed_list():
    provider, _ = build()
    assert not provider.supports(Task.TRANSLATE, "kn", "en", "general/other")
    assert not provider.supports(Task.TRANSLATE, "kn", "en", "")


def test_supports_is_false_for_transliteration_even_for_a_configured_model():
    provider, _ = build(GOOGLE_TRANSLITERATION_MODELS="some/model")
    assert not provider.supports(Task.TRANSLITERATE, "kn", "en", "some/model")


def test_mapping_only_holds_nonempty_codes():
    assert all(len(key) > 0 and len(value) > 0 for key, value in GOOGLE_LANGUAGE_CODES.items())
    assert GOOGLE_LANGUAGE_CODES["mni"] == "mni-Mtei"


@pytest.mark.parametrize(("source", "target", "model"), [
    ("kn", "kn", "general/nmt"), ("brx", "en", "general/nmt"), ("kn", "ks", "general/nmt"), ("kn", "en", "general/unknown"),
])
async def test_unsupported_request_is_bad_request_without_a_call(source, target, model):
    provider, client = build()
    with pytest.raises(ProviderError) as info:
        await provider.translate(["x"], source, target, model)
    assert info.value.kind == "bad_request"
    assert client.calls == []


# ---------------------------------------------------------------- batch size and languages
def test_batch_size_is_the_setting():
    assert build(GOOGLE_MAX_BATCH_SIZE=7)[0].batch_size == 7
    assert build()[0].batch_size == 50


def test_max_chars_is_the_per_call_limit():
    assert build()[0].max_chars == MAX_CHARS_PER_CALL == 25_000


async def test_a_chunk_built_to_batch_size_and_max_chars_is_one_call():
    provider, client = build(GOOGLE_MAX_BATCH_SIZE=5)
    by_count = [f"t{i}" for i in range(provider.batch_size)]
    by_chars = ["a" * 5000] * (provider.max_chars // 5000)
    for chunk in (by_count, by_chars):
        client.calls.clear()
        out = await provider.translate(chunk, "kn", "en", "general/nmt")
        assert len(client.calls) == 1
        assert out == [f"T:{text}" for text in chunk]


def test_languages_are_the_sorted_mapped_codes_for_an_allowed_translation_model():
    provider, _ = build()
    codes = provider.languages(Task.TRANSLATE, "general/nmt")
    assert list(codes) == sorted(GOOGLE_LANGUAGE_CODES)
    assert "mni" in codes and "mni-Mtei" not in codes and "brx" not in codes


def test_languages_are_empty_for_transliteration_and_for_an_unknown_model():
    provider, _ = build(GOOGLE_TRANSLITERATION_MODELS="some/model")
    assert tuple(provider.languages(Task.TRANSLITERATE, "some/model")) == ()
    assert tuple(provider.languages(Task.TRANSLATE, "general/other")) == ()


# ---------------------------------------------------------------- transliteration and models
async def test_transliteration_is_refused_without_a_call():
    provider, client = build()
    with pytest.raises(ProviderError) as info:
        await provider.transliterate(["x"], "kn", "en", "anything")
    assert info.value.kind == "bad_request"
    assert info.value.message == "Google transliteration is not available"
    assert client.calls == []


def test_models_come_from_settings():
    provider, _ = build(GOOGLE_TRANSLATION_MODELS="general/nmt, general/translation-llm", GOOGLE_TRANSLITERATION_MODELS="m/x")
    assert provider.models(Task.TRANSLATE) == ("general/nmt", "general/translation-llm")
    assert provider.models(Task.TRANSLITERATE) == ("m/x",)


def test_transliteration_models_are_empty_by_default():
    provider, _ = build()
    assert provider.models(Task.TRANSLITERATE) == ()
    assert provider.models(Task.TRANSLATE) == ("general/nmt",)


def test_implements_the_provider_interface():
    provider, _ = build()
    assert isinstance(provider, Provider)
    assert provider.name == "google"


# ---------------------------------------------------------------- safety of messages
@pytest.mark.parametrize("exc", [
    gexc.InvalidArgument(f"bad {SECRET_TEXT}"), gexc.PermissionDenied(f"denied {SECRET_TEXT}"),
    gexc.ServiceUnavailable(f"down {SECRET_TEXT}"), gexc.ResourceExhausted(f"slow {SECRET_TEXT}"),
    ConnectionError(f"reset {SECRET_TEXT}"), auth_exc.RefreshError(f"refresh {SECRET_TEXT}"),
])
async def test_error_messages_carry_the_class_name_never_the_exception_text(exc, sleeps):
    provider, _ = build(FakeClient(script=[exc] * 4))
    with pytest.raises(ProviderError) as info:
        await provider.translate([SECRET_TEXT], "kn", "en", "general/nmt")
    assert SECRET_TEXT not in info.value.message
    assert SECRET_TEXT not in str(info.value)
    assert type(exc).__name__ in info.value.message
    assert info.value.__cause__ is None
    assert info.value.__suppress_context__


async def test_logs_never_hold_text_or_exception_text(caplog, sleeps):
    caplog.set_level("DEBUG", logger=google_module.log.name)
    provider, _ = build(FakeClient(script=[gexc.ServiceUnavailable(f"down {SECRET_TEXT}")] * 4))
    with pytest.raises(ProviderError):
        await provider.translate([SECRET_TEXT], "kn", "en", "general/nmt")
    assert len(caplog.records) > 0
    assert SECRET_TEXT not in caplog.text


def test_repr_has_no_credentials_path():
    provider, _ = build(GOOGLE_APPLICATION_CREDENTIALS=__file__)
    assert repr(provider) == "GoogleProvider(project='proj-1', location='global')"
    assert __file__ not in repr(provider)
    assert __file__ not in str(vars(provider).get("_client", ""))


# ---------------------------------------------------------------- construction
def test_project_is_required():
    with pytest.raises(ValueError, match="GOOGLE_PROJECT_ID"):
        GoogleProvider(make_settings(), client=FakeClient())


def test_location_is_required():
    with pytest.raises(ValueError, match="GOOGLE_LOCATION"):
        GoogleProvider(make_settings(GOOGLE_PROJECT_ID="p", GOOGLE_LOCATION="  "), client=FakeClient())


def test_real_client_is_built_from_the_key_file(tmp_path, monkeypatch):
    key_path = synthetic_key_file(tmp_path / "key.json")
    seen: dict = {}

    class FakeRealClient:
        def __init__(self, *, credentials):
            seen["credentials"] = credentials

    monkeypatch.setattr(google_module.translate_v3, "TranslationServiceAsyncClient", FakeRealClient)
    provider = GoogleProvider(make_settings(GOOGLE_PROJECT_ID="p", GOOGLE_APPLICATION_CREDENTIALS=key_path))

    credentials = seen["credentials"]
    assert credentials.service_account_email == "synthetic@synthetic-project.iam.gserviceaccount.com"
    assert credentials.scopes == ["https://www.googleapis.com/auth/cloud-platform"]
    assert isinstance(provider._client, FakeRealClient)
    assert key_path not in repr(provider)


async def test_real_async_client_class_builds_without_network(tmp_path):
    key_path = synthetic_key_file(tmp_path / "key.json")
    provider = GoogleProvider(make_settings(GOOGLE_PROJECT_ID="p", GOOGLE_APPLICATION_CREDENTIALS=key_path))
    assert isinstance(provider._client, google_module.translate_v3.TranslationServiceAsyncClient)
    await provider.aclose()


@pytest.mark.parametrize("content", ["not json at all synthetic-key-marker", '{"type": "service_account"}', ""])
def test_a_broken_key_file_fails_at_construction_without_leaking_its_content(tmp_path, content):
    path = tmp_path / "bad.json"
    path.write_text(content)
    with pytest.raises(ProviderError) as info:
        GoogleProvider(make_settings(GOOGLE_PROJECT_ID="p", GOOGLE_APPLICATION_CREDENTIALS=str(path)))
    assert info.value.kind == "auth"
    assert "synthetic-key-marker" not in info.value.message
    assert str(path) not in info.value.message
    assert info.value.__cause__ is None


def test_a_missing_key_file_fails_at_construction(tmp_path):
    missing = tmp_path / "missing.json"
    with pytest.raises(ProviderError) as info:
        GoogleProvider(make_settings(GOOGLE_PROJECT_ID="p", GOOGLE_APPLICATION_CREDENTIALS=str(missing)))
    assert info.value.kind == "auth"
    assert str(missing) not in info.value.message


def test_empty_credentials_path_fails_at_construction():
    with pytest.raises(ValueError, match="GOOGLE_APPLICATION_CREDENTIALS"):
        GoogleProvider(make_settings(GOOGLE_PROJECT_ID="p"))


def test_injected_client_needs_no_key_file():
    provider = GoogleProvider(make_settings(GOOGLE_PROJECT_ID="p"), client=FakeClient())
    assert provider.name == "google"


# ---------------------------------------------------------------- aclose
async def test_aclose_closes_the_transport():
    provider, client = build()
    await provider.aclose()
    assert client.transport.closed == 1


async def test_aclose_tolerates_a_client_without_transport():
    class Bare:
        pass

    provider = GoogleProvider(make_settings(GOOGLE_PROJECT_ID="p"), client=Bare())
    await provider.aclose()


async def test_aclose_tolerates_a_synchronous_close():
    class SyncTransport:
        closed = False

        def close(self) -> None:
            self.closed = True

    class Client:
        transport = SyncTransport()

    provider = GoogleProvider(make_settings(GOOGLE_PROJECT_ID="p"), client=Client())
    await provider.aclose()
    assert Client.transport.closed


# ================================================================================================================ detection
DETECT_MODEL = "language-detection/default"
DETECT_PATH = "projects/proj-1/locations/global/models/language-detection/default"


async def test_detect_request_shape():
    provider, client = build()
    await provider.detect(["nanage shikshaka aagabeku"], DETECT_MODEL, 1)
    assert client.detect_calls == [{
        "parent": "projects/proj-1/locations/global",
        "content": "nanage shikshaka aagabeku",
        "mime_type": "text/plain",
        "model": DETECT_PATH,
        "timeout": 60.0,
        "retry": None,
    }]
    assert client.calls == []              # no translation call


async def test_detect_location_and_timeout_come_from_the_settings():
    provider, client = build(GOOGLE_LOCATION="us-central1", GOOGLE_TIMEOUT_SECONDS=7.5)
    await provider.detect(["x"], DETECT_MODEL, 1)
    call = client.detect_calls[0]
    assert call["parent"] == "projects/proj-1/locations/us-central1"
    assert call["model"] == "projects/proj-1/locations/us-central1/models/language-detection/default"
    assert call["timeout"] == 7.5 and call["retry"] is None


async def test_detect_makes_one_call_per_text_and_keeps_the_order():
    def by_text(kwargs):
        return [(kwargs["content"].split("-")[0], 0.5)]

    provider, client = build()
    client.detect_script = [by_text] * 4
    out = await provider.detect(["kn-1", "hi-2", "ta-3", "te-4"], DETECT_MODEL, 1)
    assert [call["content"] for call in client.detect_calls] == ["kn-1", "hi-2", "ta-3", "te-4"]
    assert [found[0].language for found in out] == ["kn", "hi", "ta", "te"]


def test_google_detects_one_text_per_call():
    assert build()[0].detect_batch_size == 1
    assert build(GOOGLE_MAX_BATCH_SIZE=7)[0].detect_batch_size == 1


async def test_detect_with_no_texts_makes_no_call():
    provider, client = build()
    assert await provider.detect([], DETECT_MODEL, 1) == []
    assert client.detect_calls == []


async def test_detect_sorts_best_first_and_cuts_to_top_k():
    provider, client = build()
    client.detect_script = [[("en", 0.1), ("hi", 0.5), ("kn", 0.7), ("ta", 0.2)]] * 3
    assert [g.language for g in (await provider.detect(["a"], DETECT_MODEL, 5))[0]] == ["kn", "hi", "ta", "en"]
    assert [g.language for g in (await provider.detect(["a"], DETECT_MODEL, 2))[0]] == ["kn", "hi"]
    assert [g.language for g in (await provider.detect(["a"], DETECT_MODEL, 1))[0]] == ["kn"]


async def test_detect_maps_the_google_code_of_manipuri_to_the_api_code():
    provider, client = build()
    client.detect_script = [[("mni-Mtei", 0.8), ("mni", 0.1), ("bn", 0.05)]]
    out = await provider.detect(["a"], DETECT_MODEL, 3)
    assert [g.language for g in out[0]] == ["mni", "mni", "bn"]


async def test_detect_passes_on_a_code_it_does_not_map():
    provider, client = build()
    client.detect_script = [[("zh-CN", 0.8), (" kn ", 0.1)]]
    assert [g.language for g in (await provider.detect(["a"], DETECT_MODEL, 2))[0]] == ["zh-CN", "kn"]


async def test_detect_script_is_guessed_from_the_letters_because_google_gives_none():
    provider, client = build()
    out = await provider.detect(["ನನಗೆ ಶಿಕ್ಷಕ ಆಗಬೇಕು", "nanage shikshaka aagabeku", "मुझे शिक्षक बनना है", "12345"], DETECT_MODEL, 1)
    assert [found[0].script for found in out] == ["Knda", "Latn", "Deva", None]


async def test_detect_confidence_is_rounded_and_a_guess_outside_zero_to_one_is_dropped():
    provider, client = build()
    client.detect_script = [[("kn", 0.123456), ("hi", 1.5), ("ta", -0.1), ("te", 1.0), ("", 0.9)]]
    out = await provider.detect(["a"], DETECT_MODEL, 5)
    assert out == [[Prediction("te", "Latn", 1.0), Prediction("kn", "Latn", 0.1235)]]


async def test_detect_with_no_languages_in_the_answer_is_an_empty_list():
    provider, client = build()
    client.detect_script = [[]]
    assert await provider.detect(["a"], DETECT_MODEL, 1) == [[]]


async def test_detect_with_a_model_outside_the_allow_list_is_a_bad_request_without_a_call():
    provider, client = build()
    for model in ("general/nmt", "language-detection/other", ""):
        with pytest.raises(ProviderError) as info:
            await provider.detect(["x"], model, 1)
        assert info.value.kind == "bad_request"
        assert info.value.message == "model is not allowed for detection"
    assert client.detect_calls == []


async def test_the_detection_models_come_from_the_settings():
    provider, client = build(GOOGLE_DETECTION_MODELS="language-detection/default, language-detection/v2")
    assert provider.detection_models() == ("language-detection/default", "language-detection/v2")
    await provider.detect(["x"], "language-detection/v2", 1)
    assert client.detect_calls[0]["model"].endswith("/models/language-detection/v2")
    assert build()[0].detection_models() == (DETECT_MODEL,)


@pytest.mark.parametrize("top_k", [0, -1, 101])
async def test_detect_top_k_outside_the_range_is_refused_without_a_call(top_k):
    provider, client = build()
    with pytest.raises(ValueError, match="top_k"):
        await provider.detect(["x"], DETECT_MODEL, top_k)
    assert client.detect_calls == []


@pytest.mark.parametrize("exc", [
    gexc.InvalidArgument("m"), gexc.FailedPrecondition("m"), ValueError("m"), UnicodeEncodeError("utf-8", "x", 0, 1, "m"),
])
async def test_detect_bad_request_classes_are_not_retried(exc, sleeps):
    provider, client = build()
    client.detect_script = [exc]
    with pytest.raises(ProviderError) as info:
        await provider.detect(["x"], DETECT_MODEL, 1)
    assert info.value.kind == "bad_request" and len(client.detect_calls) == 1 and sleeps.delays == []


async def test_detect_not_found_is_service_without_retry(sleeps):
    provider, client = build()
    client.detect_script = [gexc.NotFound("m")]
    with pytest.raises(ProviderError) as info:
        await provider.detect(["x"], DETECT_MODEL, 1)
    assert info.value.kind == "service" and "NotFound" in info.value.message
    assert len(client.detect_calls) == 1 and sleeps.delays == []


@pytest.mark.parametrize("exc", [gexc.PermissionDenied("m"), gexc.Unauthenticated("m"), auth_exc.RefreshError("m")])
async def test_detect_auth_classes_are_not_retried(exc, sleeps):
    provider, client = build()
    client.detect_script = [exc]
    with pytest.raises(ProviderError) as info:
        await provider.detect(["x"], DETECT_MODEL, 1)
    assert info.value.kind == "auth" and len(client.detect_calls) == 1 and sleeps.delays == []


async def test_detect_a_retryable_refresh_error_is_retried_then_service(sleeps):
    provider, client = build()
    client.detect_script = [auth_exc.RefreshError("m", retryable=True)] * 4
    with pytest.raises(ProviderError) as info:
        await provider.detect(["x"], DETECT_MODEL, 1)
    assert info.value.kind == "service" and len(client.detect_calls) == 4 and sleeps.delays == [0.5, 1.0, 2.0]


@pytest.mark.parametrize("exc_class", [
    gexc.ServiceUnavailable, gexc.DeadlineExceeded, gexc.InternalServerError, gexc.GatewayTimeout, gexc.Aborted, gexc.Unknown,
])
async def test_detect_transient_classes_are_retried_then_service(exc_class, sleeps):
    provider, client = build()
    client.detect_script = [exc_class("m")] * 4
    with pytest.raises(ProviderError) as info:
        await provider.detect(["x"], DETECT_MODEL, 1)
    assert info.value.kind == "service" and len(client.detect_calls) == 4 and sleeps.delays == [0.5, 1.0, 2.0]


@pytest.mark.parametrize("exc", [ConnectionResetError("m"), TimeoutError("m"), auth_exc.TransportError("m"), gexc.RetryError("m", None)])
async def test_detect_network_errors_are_retried_then_service(exc, sleeps):
    provider, client = build()
    client.detect_script = [exc] * 4
    with pytest.raises(ProviderError) as info:
        await provider.detect(["x"], DETECT_MODEL, 1)
    assert info.value.kind == "service" and len(client.detect_calls) == 4


@pytest.mark.parametrize("exc_class", [gexc.ResourceExhausted, gexc.TooManyRequests])
async def test_detect_throttling_is_retried_then_quota(exc_class, sleeps):
    provider, client = build()
    client.detect_script = [exc_class("m")] * 4
    with pytest.raises(ProviderError) as info:
        await provider.detect(["x"], DETECT_MODEL, 1)
    assert info.value.kind == "quota" and len(client.detect_calls) == 4 and sleeps.delays == [0.5, 1.0, 2.0]


async def test_detect_recovers_when_a_retry_succeeds_and_sends_the_same_request(sleeps):
    provider, client = build()
    client.detect_script = [gexc.ServiceUnavailable("m"), gexc.ResourceExhausted("m")]
    out = await provider.detect(["x"], DETECT_MODEL, 1)
    assert out[0][0].language == "kn" and len(client.detect_calls) == 3 and sleeps.delays == [0.5, 1.0]
    assert client.detect_calls[0] == client.detect_calls[1] == client.detect_calls[2]


async def test_detect_zero_retries_means_one_attempt_and_the_backoff_follows_the_setting(sleeps):
    provider, client = build(GOOGLE_MAX_RETRIES=0)
    client.detect_script = [gexc.ServiceUnavailable("m")]
    with pytest.raises(ProviderError):
        await provider.detect(["x"], DETECT_MODEL, 1)
    assert len(client.detect_calls) == 1 and sleeps.delays == []
    provider, client = build(GOOGLE_MAX_RETRIES=2, PROVIDER_RETRY_BACKOFF_SECONDS=3.0)
    client.detect_script = [gexc.ServiceUnavailable("m")] * 3
    with pytest.raises(ProviderError):
        await provider.detect(["x"], DETECT_MODEL, 1)
    assert sleeps.delays == [3.0, 6.0]


async def test_detect_the_failure_of_a_later_text_fails_the_call(sleeps):
    provider, client = build()
    client.detect_script = [[("kn", 0.9)], gexc.InvalidArgument("m")]
    with pytest.raises(ProviderError) as info:
        await provider.detect(["a", "b"], DETECT_MODEL, 1)
    assert info.value.kind == "bad_request"


async def test_detect_unexpected_programming_errors_are_not_swallowed():
    provider, client = build()
    client.detect_script = [KeyError("bug")]
    with pytest.raises(KeyError):
        await provider.detect(["x"], DETECT_MODEL, 1)


async def test_detect_error_messages_and_logs_have_no_text(caplog, sleeps):
    caplog.set_level("DEBUG", logger=google_module.log.name)
    provider, client = build()
    client.detect_script = [gexc.ServiceUnavailable(SECRET_TEXT)] * 4
    with pytest.raises(ProviderError) as info:
        await provider.detect([SECRET_TEXT], DETECT_MODEL, 1)
    assert SECRET_TEXT not in info.value.message and SECRET_TEXT not in caplog.text
    assert [record.getMessage() for record in caplog.records] == [
        "google detect will retry", "google detect will retry", "google detect will retry", "google detect failed"]
    assert caplog.records[-1].reason == "ServiceUnavailable" and caplog.records[-1].attempts == 4


async def test_the_translate_log_messages_and_error_message_are_unchanged(caplog, sleeps):
    caplog.set_level("DEBUG", logger=google_module.log.name)
    provider, _ = build(FakeClient(script=[gexc.ServiceUnavailable("m")] * 4))
    with pytest.raises(ProviderError) as info:
        await provider.translate(["x"], "kn", "en", "general/nmt")
    assert info.value.message == "Google translation failed (ServiceUnavailable)"
    assert [record.getMessage() for record in caplog.records] == [
        "google translate will retry", "google translate will retry", "google translate will retry", "google translate failed"]
    assert (caplog.records[0].reason, caplog.records[0].attempt, caplog.records[0].delay_seconds) == ("ServiceUnavailable", 1, 0.5)


async def test_detect_error_message_says_detection():
    provider, client = build()
    client.detect_script = [gexc.InvalidArgument("m")]
    with pytest.raises(ProviderError) as info:
        await provider.detect(["x"], DETECT_MODEL, 1)
    assert info.value.message == "Google detection failed (InvalidArgument)"


def test_google_detects_but_cannot_transliterate_and_translate_in_one_call():
    provider, _ = build()
    assert isinstance(provider, Detector) and isinstance(provider, Provider)
    assert not isinstance(provider, TransliterateTranslator)
    assert not hasattr(provider, "transliterate_translate")
