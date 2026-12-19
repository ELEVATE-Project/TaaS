from __future__ import annotations

import pytest

from tests.helpers_ops import capture_logs
from translation_service.log import REDACTED, clear_context, get_logger, make_redactor

SECRET_KEYS = ["token", "authorization", "password", "secret", "key", "credentials"]
CONTENT_KEYS = ["text", "texts", "items", "body", "payload"]
PAYLOAD_KEYS = ["text", "texts", "items", "payload"]


@pytest.fixture(autouse=True)
def _clean_context():
    clear_context()


@pytest.mark.parametrize("key", SECRET_KEYS + CONTENT_KEYS)
def test_every_sensitive_key_is_redacted_by_default(key):
    capture = capture_logs()
    get_logger("t").info("event", **{key: "the-value"})
    assert capture.lines()[0][key] == REDACTED
    assert "the-value" not in capture.raw()


@pytest.mark.parametrize("key", ["request_text", "api_key", "access_token", "Authorization", "requestBody", "db-password", "client_secret"])
def test_keys_that_contain_a_sensitive_word_are_redacted(key):
    capture = capture_logs()
    get_logger("t").info("event", **{key: "the-value"})
    assert capture.lines()[0][key] == REDACTED


@pytest.mark.parametrize("key", PAYLOAD_KEYS)
def test_log_payloads_lets_text_texts_items_payload_through(key):
    capture = capture_logs(LOG_PAYLOADS=True)
    get_logger("t").info("event", **{key: "visible"})
    assert capture.lines()[0][key] == "visible"


@pytest.mark.parametrize("key", ["body", *SECRET_KEYS])
def test_log_payloads_never_lets_a_body_or_a_secret_through(key):
    capture = capture_logs(LOG_PAYLOADS=True)
    get_logger("t").info("event", **{key: "still-hidden"})
    assert capture.lines()[0][key] == REDACTED


def test_log_payloads_does_not_expose_a_token_inside_a_payload_dictionary():
    capture = capture_logs(LOG_PAYLOADS=True)
    get_logger("t").info("event", payload={"text": "ok", "token": "t0ps3cret", "nested": {"authorization": "Bearer abc"}})
    line = capture.lines()[0]
    assert line["payload"] == {"text": "ok", "token": REDACTED, "nested": {"authorization": REDACTED}}


def test_counts_under_content_like_names_are_kept():
    capture = capture_logs()
    get_logger("t").info("request", items=3, failed_items=1, chars=42, texts=0, body=None)
    line = capture.lines()[0]
    assert (line["items"], line["failed_items"], line["chars"], line["texts"], line["body"]) == (3, 1, 42, 0, None)


def test_a_list_under_items_is_redacted_even_though_a_number_is_not():
    capture = capture_logs()
    get_logger("t").info("event", items=[{"id": "a", "text": "hello"}])
    assert capture.lines()[0]["items"] == REDACTED


def test_sensitive_keys_inside_a_dictionary_under_a_harmless_name_are_redacted():
    capture = capture_logs()
    get_logger("t").info("event", headers={"authorization": "Bearer abc", "accept": "json"}, rows=[{"password": "p"}])
    line = capture.lines()[0]
    assert line["headers"] == {"authorization": REDACTED, "accept": "json"}
    assert line["rows"] == [{"password": REDACTED}]


def test_harmless_fields_are_untouched():
    capture = capture_logs()
    get_logger("t").info("event", endpoint="POST /v1/translate", error_kind="service", source_language="kn", max_tokens_used=5)
    line = capture.lines()[0]
    assert line["endpoint"] == "POST /v1/translate"
    assert line["error_kind"] == "service"
    assert line["max_tokens_used"] == 5


def test_the_event_message_itself_is_not_touched():
    capture = capture_logs()
    get_logger("t").info("token")
    assert capture.lines()[0]["event"] == "token"


def test_redaction_also_covers_standard_library_records_that_carry_context():
    import logging

    from translation_service.log import bind_context
    capture = capture_logs()
    bind_context(token="should-not-appear")
    logging.getLogger("lib").warning("hello")
    assert capture.lines()[0]["token"] == REDACTED


def test_the_processor_can_be_used_on_its_own():
    redact = make_redactor(False)
    assert redact(None, "info", {"event": "e", "text": "x", "id": "ok"}) == {"event": "e", "text": REDACTED, "id": "ok"}
