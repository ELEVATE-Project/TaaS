from __future__ import annotations

import logging

import pytest
import structlog

from tests.helpers_ops import capture_logs
from translation_service.log import HANDLER_MARK, REDACTED, bind_context, clear_context, configure_logging, get_logger


@pytest.fixture(autouse=True)
def _clean_context():
    clear_context()
    yield
    clear_context()


def test_json_format_gives_one_parsable_object_per_line_with_iso_utc_timestamp():
    capture = capture_logs(LOG_FORMAT="json")
    get_logger("t").info("hello", answer=42)
    (line,) = capture.lines()
    assert line["event"] == "hello"
    assert line["answer"] == 42
    assert line["level"] == "info"
    assert line["logger"] == "t"
    assert line["timestamp"].endswith("Z")
    assert "T" in line["timestamp"]


def test_console_format_is_not_json():
    capture = capture_logs(LOG_FORMAT="console")
    get_logger("t").info("hello", answer=42)
    text = capture.raw()
    assert "hello" in text and "answer" in text
    assert not text.lstrip().startswith("{")


def test_bound_context_variables_are_on_every_line():
    capture = capture_logs()
    bind_context(request_id="req_1", caller_trace_id="c-9", tenant_id="t1", service_id="s1")
    get_logger("t").info("one")
    get_logger("t").warning("two")
    for line in capture.lines():
        assert (line["request_id"], line["caller_trace_id"], line["tenant_id"], line["service_id"]) == ("req_1", "c-9", "t1", "s1")


def test_level_comes_from_the_settings():
    capture = capture_logs(LOG_LEVEL="WARNING")
    get_logger("t").info("quiet")
    get_logger("t").warning("loud")
    assert [line["event"] for line in capture.lines()] == ["loud"]


def test_standard_library_loggers_go_through_the_same_json_format():
    capture = capture_logs()
    logging.getLogger("some.library").warning("from stdlib")
    (line,) = capture.lines()
    assert line["event"] == "from stdlib"
    assert line["logger"] == "some.library"
    assert line["level"] == "warning"


def test_standard_library_lines_carry_the_bound_request_id():
    capture = capture_logs()
    bind_context(request_id="req_7")
    logging.getLogger("some.library").warning("x")
    assert capture.lines()[0]["request_id"] == "req_7"


def test_calling_configure_twice_leaves_one_handler_and_one_line_per_event():
    capture_logs()
    capture = capture_logs()
    ours = [h for h in logging.getLogger().handlers if getattr(h, HANDLER_MARK, False)]
    assert len(ours) == 1
    get_logger("t").info("once")
    assert len(capture.lines()) == 1


def test_uvicorn_loggers_are_handed_to_our_handler():
    uvicorn_logger = logging.getLogger("uvicorn.error")
    uvicorn_logger.addHandler(logging.NullHandler())
    uvicorn_logger.propagate = False
    capture = capture_logs()
    assert uvicorn_logger.propagate is True and uvicorn_logger.handlers == []
    uvicorn_logger.warning("started")
    assert capture.lines()[0]["event"] == "started"


@pytest.mark.parametrize("name", ["httpx", "httpcore", "asyncio"])
def test_chatty_libraries_are_silenced_below_warning(name):
    capture = capture_logs(LOG_LEVEL="DEBUG")
    logging.getLogger(name).info("HTTP Request: POST https://example.invalid")
    logging.getLogger(name).debug("noise")
    assert capture.lines() == []
    logging.getLogger(name).warning("real problem")
    assert len(capture.lines()) == 1


def test_exception_info_is_rendered_into_the_line():
    capture = capture_logs()
    try:
        raise ValueError("boom")
    except ValueError:
        get_logger("t").error("failed", exc_info=True)
    assert "ValueError" in capture.lines()[0]["exception"]


def test_structlog_is_left_reconfigurable():
    capture_logs(LOG_FORMAT="json")
    capture = capture_logs(LOG_FORMAT="json", LOG_LEVEL="ERROR")
    get_logger("t").warning("hidden")
    assert capture.lines() == []
    assert structlog.is_configured()


def test_configure_logging_is_importable_with_the_documented_signature(settings):
    assert configure_logging(settings) is None
    assert REDACTED == "[redacted]"
