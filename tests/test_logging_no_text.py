"""End to end: texts sent through the real app never reach a log line (plan section 9)."""
from __future__ import annotations

import pytest

from tests.conftest import make_settings
from tests.helpers_core import FakeProvider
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
