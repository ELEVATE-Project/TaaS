from __future__ import annotations

import pytest

from tests.conftest import make_settings
from tests.helpers_ops import MARKER_TEXT, FakeSessionmaker, build_test_app, capture_logs, client_for
from translation_service.tracing import MAX_HEADER_TRACE_CHARS, new_request_id, valid_trace_value

SUMMARY_FIELDS = {
    "endpoint", "http_status", "latency_ms", "provider", "model", "source_language", "target_language", "items", "chars",
    "failed_items", "error_kind", "tenant_id", "service_id", "caller_trace_id", "request_id",
}


async def get(path: str, headers: dict[str, str | bytes] | None = None, app=None):
    app = app if app is not None else build_test_app()
    async with client_for(app) as client:
        return await client.get(path, headers=headers)


def test_request_ids_are_prefixed_and_unique():
    ids = {new_request_id() for _ in range(50)}
    assert len(ids) == 50
    assert all(i.startswith("req_") and len(i) > 10 for i in ids)


@pytest.mark.parametrize("value, expected", [
    ("abc-123", "abc-123"),
    ("a", "a"),
    ("x" * MAX_HEADER_TRACE_CHARS, "x" * MAX_HEADER_TRACE_CHARS),
    ("workflow id: with spaces", "workflow id: with spaces"),
    ("x" * (MAX_HEADER_TRACE_CHARS + 1), None),
    ("", None),
    ("   ", None),
    ("tab\there", None),
    ("new\nline", None),
    ("ಕನ್ನಡ", None),
    (None, None),
])
def test_valid_trace_value_rules(value, expected):
    assert valid_trace_value(value) == expected


async def test_response_header_is_our_own_id_and_the_summary_uses_it():
    capture = capture_logs()
    response = await get("/ping")
    request_id = response.headers["X-Request-ID"]
    assert request_id.startswith("req_")
    (line,) = capture.events("request")
    assert line["request_id"] == request_id


async def test_a_valid_caller_header_is_stored_as_caller_trace_id_but_never_echoed_as_the_id():
    capture = capture_logs()
    response = await get("/ping", {"X-Request-ID": "workflow-42"})
    assert response.headers["X-Request-ID"] != "workflow-42"
    assert response.headers["X-Request-ID"].startswith("req_")
    (line,) = capture.events("request")
    assert line["caller_trace_id"] == "workflow-42"


@pytest.mark.parametrize("bad", ["x" * 201, "   ", "caf\u00e9".encode("latin-1")])
async def test_an_invalid_caller_header_is_ignored_silently(bad):
    capture = capture_logs()
    response = await get("/ping", {"X-Request-ID": bad})
    assert response.status_code == 200
    assert response.headers["X-Request-ID"].startswith("req_")
    (line,) = capture.events("request")
    assert line["caller_trace_id"] is None
    assert capture.events("request_rejected") == []


async def test_an_overlong_caller_header_is_ignored_while_the_limit_itself_is_accepted():
    capture = capture_logs()
    await get("/ping", {"X-Request-ID": "y" * 200})
    assert capture.events("request")[0]["caller_trace_id"] == "y" * 200


async def test_a_body_trace_id_set_by_the_route_wins_over_the_header():
    capture = capture_logs()
    await get("/body-trace", {"X-Request-ID": "from-the-header"})
    assert capture.events("request")[0]["caller_trace_id"] == "from-the-body"


async def test_traceparent_is_logged_as_a_field_only():
    capture = capture_logs()
    traceparent = "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"
    response = await get("/ping", {"traceparent": traceparent})
    assert "traceparent" not in response.headers
    (line,) = capture.events("request")
    assert line["traceparent"] == traceparent
    assert line["caller_trace_id"] is None


async def test_no_traceparent_field_when_the_header_is_absent_or_invalid():
    capture = capture_logs()
    await get("/ping")
    await get("/ping", {"traceparent": "t" * 500})
    assert all("traceparent" not in line for line in capture.events("request"))


async def test_exactly_one_summary_line_with_the_documented_fields():
    capture = capture_logs()
    await get("/work")
    (line,) = capture.events("request")
    assert SUMMARY_FIELDS <= set(line)
    assert line["endpoint"] == "GET /work"
    assert line["http_status"] == 200
    assert isinstance(line["latency_ms"], int) and line["latency_ms"] >= 0
    assert (line["provider"], line["model"], line["source_language"], line["target_language"]) == ("bhashini", "m1", "kn", "en")
    assert (line["items"], line["chars"], line["failed_items"], line["error_kind"]) == (3, 42, 1, "service")
    assert (line["tenant_id"], line["service_id"]) == ("tenant-a", "00000000-0000-0000-0000-000000000001")
    assert line["level"] == "info"


async def test_the_endpoint_of_a_summary_is_the_route_template_not_the_concrete_path():
    capture = capture_logs()
    await get("/items/abc-123")
    assert capture.events("request")[0]["endpoint"] == "GET /items/{item_id}"


async def test_an_unmatched_path_keeps_the_concrete_path_and_is_logged_as_404():
    capture = capture_logs()
    response = await get("/nowhere")
    assert response.status_code == 404
    line = capture.events("request")[0]
    assert (line["endpoint"], line["http_status"]) == ("GET /nowhere", 404)


async def test_client_errors_are_logged_at_info_and_5xx_at_error():
    capture = capture_logs()
    await get("/nowhere")
    await get("/unavailable")
    not_found, bad_gateway = capture.events("request")
    assert (not_found["http_status"], not_found["level"]) == (404, "info")
    assert (bad_gateway["http_status"], bad_gateway["level"]) == (502, "error")


async def test_request_id_is_bound_to_log_lines_written_while_handling():
    capture = capture_logs()
    app = build_test_app()

    @app.get("/logs-inside")
    async def logs_inside():
        from translation_service.log import get_logger
        get_logger("route").info("inside")
        return {}

    response = await get("/logs-inside", {"X-Request-ID": "trace-1"}, app=app)
    (inside,) = capture.events("inside")
    assert inside["request_id"] == response.headers["X-Request-ID"]
    assert inside["caller_trace_id"] == "trace-1"


async def test_unhandled_exception_becomes_a_clean_500_that_keeps_the_request_id():
    capture_logs()
    response = await get("/boom")
    assert response.status_code == 500
    assert response.json() == {"detail": "Internal server error."}
    assert response.headers["X-Request-ID"].startswith("req_")
    assert MARKER_TEXT not in response.text


async def test_unhandled_exception_is_logged_with_its_class_and_stack_but_not_its_message():
    capture = capture_logs()
    response = await get("/boom")
    (error,) = capture.events("unhandled_exception")
    assert error["exception_class"] == "builtins.RuntimeError"
    assert "in boom" in error["stack_trace"]
    assert error["request_id"] == response.headers["X-Request-ID"]
    assert MARKER_TEXT not in capture.raw()
    (summary,) = capture.events("request")
    assert (summary["http_status"], summary["level"]) == (500, "error")


async def test_the_body_of_a_failing_request_is_not_logged():
    capture = capture_logs(LOG_PAYLOADS=False)
    app = build_test_app()

    @app.post("/explode")
    async def explode(request_body: dict):
        raise ValueError("bad")

    async with client_for(app) as client:
        response = await client.post("/explode", json={"text": MARKER_TEXT})
    assert response.status_code == 500
    assert MARKER_TEXT not in capture.raw()


async def test_no_request_log_row_is_attempted_when_the_database_switch_is_off():
    sessionmaker = FakeSessionmaker()
    await get("/work", app=build_test_app(make_settings(REQUEST_LOG_DB=False), sessionmaker=sessionmaker))
    assert sessionmaker.calls == []


async def test_no_request_log_row_is_attempted_without_tenant_and_service():
    sessionmaker = FakeSessionmaker()
    await get("/ping", app=build_test_app(make_settings(REQUEST_LOG_DB=True), sessionmaker=sessionmaker))
    assert sessionmaker.calls == []


async def test_a_request_with_a_tenant_attempts_the_row_when_the_switch_is_on():
    sessionmaker = FakeSessionmaker()
    await get("/work", app=build_test_app(make_settings(REQUEST_LOG_DB=True), sessionmaker=sessionmaker))
    assert sessionmaker.calls == ["session"]
