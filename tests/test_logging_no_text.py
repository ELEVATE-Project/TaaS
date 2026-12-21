"""End to end: texts sent through the real app never reach a log line (plan section 9)."""
from __future__ import annotations

import pytest

from tests.conftest import make_settings
from tests.helpers_core import FakeProvider
from tests.helpers_detect import FakeFullProvider
from tests.helpers_ops import MARKER_TEXT, FakeSessionmaker, capture_logs, client_for
from translation_service.errors import ProviderError
from translation_service.main import create_app
from translation_service.providers.registry import ProviderRegistry

SECRET = "svc_do_not_log_this_token"


def run_app(override_auth, provider: FakeProvider, **settings):
    registry = ProviderRegistry({"fake": provider})
    return override_auth(create_app(make_settings(**settings), sessionmaker=FakeSessionmaker(), registry=registry))


def body(**overrides):
    base = {"provider": "fake", "model": "m1", "source_language": "kn", "target_language": "en",
            "items": [{"id": "a", "text": MARKER_TEXT}, {"id": "b", "text": "second " + MARKER_TEXT}]}
    base.update(overrides)
    return base


async def post(app, path="/v1/translate", **overrides):
    async with client_for(app) as client:
        return await client.post(path, json=body(**overrides), headers={"Authorization": f"Bearer {SECRET}", "X-Tenant-Id": "test-tenant"})


async def test_a_successful_translation_leaves_no_text_and_no_token_in_the_logs(override_auth):
    app = run_app(override_auth, FakeProvider())
    capture = capture_logs()
    response = await post(app)
    assert response.status_code == 200
    assert MARKER_TEXT in response.text                      # the caller does get its text back
    assert MARKER_TEXT not in capture.raw()
    assert SECRET not in capture.raw()
    (summary,) = capture.events("request")
    assert (summary["items"], summary["http_status"], summary["endpoint"]) == (2, 200, "POST /v1/translate")


async def test_a_provider_failure_message_never_carries_the_text_into_the_logs(override_auth):
    def failing(task, texts):
        raise ProviderError("provider unavailable")
    app = run_app(override_auth, FakeProvider(handler=failing))
    capture = capture_logs()
    response = await post(app)
    assert response.status_code == 502
    assert MARKER_TEXT not in capture.raw()


async def test_an_unexpected_provider_exception_message_is_not_logged_or_returned(override_auth):
    def exploding(task, texts):
        raise RuntimeError(f"cannot do {texts[0]}")
    app = run_app(override_auth, FakeProvider(handler=exploding))
    capture = capture_logs()
    response = await post(app)
    assert response.status_code in (500, 502)            # the core turns it into a provider failure; either way no text leaves
    assert MARKER_TEXT not in capture.raw() and MARKER_TEXT not in response.text


@pytest.mark.parametrize("overrides", [{"source_language": "not a code"}, {"provider": "unknown"}, {"items": []}])
async def test_a_rejected_request_does_not_log_the_texts_it_contained(override_auth, overrides):
    app = run_app(override_auth, FakeProvider())
    capture = capture_logs()
    response = await post(app, **overrides)
    assert response.status_code == 422
    assert MARKER_TEXT not in capture.raw()


async def test_the_summary_line_keeps_counts_not_texts_even_with_log_payloads_on(override_auth):
    app = run_app(override_auth, FakeProvider(), LOG_PAYLOADS=True)
    capture = capture_logs(LOG_PAYLOADS=True)
    await post(app)
    assert SECRET not in capture.raw()
    assert all(isinstance(line.get("items"), int) for line in capture.events("request"))


# --- the two newer endpoints -----------------------------------------------------------------------------------------------------

def romanized_body(**overrides):
    base = {"provider": "fake", "model": "m1", "transliteration_model": "x1", "source_language": "kn",
            "items": [{"id": "a", "text": MARKER_TEXT}, {"id": "b", "text": "second " + MARKER_TEXT}]}
    base.update(overrides)
    return base


def detection_body(**overrides):
    base = {"provider": "fake", "model": "d1", "items": [{"id": "a", "text": MARKER_TEXT}, {"id": "b", "text": "second " + MARKER_TEXT}]}
    base.update(overrides)
    return base


async def post_json(app, path: str, payload: dict):
    async with client_for(app) as client:
        return await client.post(path, json=payload, headers={"Authorization": f"Bearer {SECRET}", "X-Tenant-Id": "test-tenant"})


async def test_a_successful_transliterate_translate_leaves_no_text_and_no_token_in_the_logs(override_auth):
    app = run_app(override_auth, FakeFullProvider(name="fake"))
    capture = capture_logs()
    response = await post_json(app, "/v1/transliterate-translate", romanized_body())
    assert response.status_code == 200
    assert MARKER_TEXT in response.text and "NATIVE:" in response.text           # the caller does get its texts back
    assert MARKER_TEXT not in capture.raw() and SECRET not in capture.raw()
    (summary,) = capture.events("request")
    assert (summary["items"], summary["http_status"], summary["endpoint"]) == (2, 200, "POST /v1/transliterate-translate")
    assert (summary["provider"], summary["model"], summary["source_language"], summary["target_language"]) == ("fake", "m1", "kn", "en")


async def test_a_successful_detection_leaves_no_text_and_no_token_in_the_logs(override_auth):
    app = run_app(override_auth, FakeFullProvider(name="fake", detection_models=("d1",)))
    capture = capture_logs()
    response = await post_json(app, "/v1/detect-language", detection_body())
    assert response.status_code == 200
    assert "predictions" in response.text and MARKER_TEXT not in response.text      # the answer holds no text at all
    assert MARKER_TEXT not in capture.raw() and SECRET not in capture.raw()
    (summary,) = capture.events("request")
    assert (summary["items"], summary["http_status"], summary["endpoint"]) == (2, 200, "POST /v1/detect-language")
    assert (summary["provider"], summary["model"]) == ("fake", "d1")


@pytest.mark.parametrize("path, make_body", [("/v1/transliterate-translate", romanized_body), ("/v1/detect-language", detection_body)])
async def test_a_provider_failure_never_carries_the_text_into_the_logs(override_auth, path, make_body):
    def failing(*args):
        raise ProviderError("provider unavailable")

    app = run_app(override_auth, FakeFullProvider(name="fake", detection_models=("d1",),
                                                  detect_handler=lambda t, m, k: failing(), two_step_handler=lambda t: failing()))
    capture = capture_logs()
    response = await post_json(app, path, make_body())
    assert response.status_code == 502
    assert MARKER_TEXT not in capture.raw() and MARKER_TEXT not in response.text


@pytest.mark.parametrize("path, make_body", [("/v1/transliterate-translate", romanized_body), ("/v1/detect-language", detection_body)])
async def test_an_unexpected_provider_exception_message_is_not_logged_or_returned_by_the_new_endpoints(override_auth, path, make_body):
    def exploding(texts, *rest):
        raise RuntimeError(f"cannot do {texts[0]}")

    provider = FakeFullProvider(name="fake", detection_models=("d1",), detect_handler=exploding, two_step_handler=exploding)
    app = run_app(override_auth, provider)
    capture = capture_logs()
    response = await post_json(app, path, make_body())
    assert response.status_code == 502
    assert MARKER_TEXT not in capture.raw() and MARKER_TEXT not in response.text
    assert [line["error_class"] for line in capture.events("provider_call_unexpected_error")] == ["RuntimeError"]


@pytest.mark.parametrize("path, make_body, overrides", [
    ("/v1/transliterate-translate", romanized_body, {"source_language": "en"}),
    ("/v1/transliterate-translate", romanized_body, {"provider": "unknown"}),
    ("/v1/transliterate-translate", romanized_body, {"transliteration_model": None}),
    ("/v1/transliterate-translate", romanized_body, {"items": []}),
    ("/v1/detect-language", detection_body, {"top_k": 9}),
    ("/v1/detect-language", detection_body, {"provider": "unknown"}),
    ("/v1/detect-language", detection_body, {"model": "nope"}),
    ("/v1/detect-language", detection_body, {"items": []}),
])
async def test_a_rejected_request_to_the_new_endpoints_does_not_log_the_texts_it_contained(override_auth, path, make_body, overrides):
    app = run_app(override_auth, FakeFullProvider(name="fake", detection_models=("d1",)))
    capture = capture_logs()
    response = await post_json(app, path, make_body(**overrides))
    assert response.status_code == 422
    assert MARKER_TEXT not in capture.raw() and MARKER_TEXT not in response.text


async def test_the_glossary_path_of_transliterate_translate_logs_no_text(override_auth):
    from tests.helpers_core import FakeGlossary
    registry = ProviderRegistry({"fake": FakeFullProvider(name="fake")})
    app = override_auth(create_app(make_settings(), sessionmaker=FakeSessionmaker(), registry=registry, glossary_applier=FakeGlossary()))
    capture = capture_logs()
    response = await post_json(app, "/v1/transliterate-translate", romanized_body(options={"glossary": "replace"}))
    assert response.status_code == 200
    assert MARKER_TEXT not in capture.raw()


async def test_the_new_summary_lines_keep_counts_not_texts_even_with_log_payloads_on(override_auth):
    app = run_app(override_auth, FakeFullProvider(name="fake", detection_models=("d1",)), LOG_PAYLOADS=True)
    capture = capture_logs(LOG_PAYLOADS=True)
    await post_json(app, "/v1/transliterate-translate", romanized_body())
    await post_json(app, "/v1/detect-language", detection_body())
    assert SECRET not in capture.raw() and MARKER_TEXT not in capture.raw()
    assert len(capture.events("request")) == 2 and all(isinstance(line.get("items"), int) for line in capture.events("request"))
