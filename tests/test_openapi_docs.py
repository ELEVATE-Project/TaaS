"""The text of the OpenAPI document (the public API reference is rendered from it): operations are described, examples are true."""
from __future__ import annotations

import pytest

from tests.conftest import make_settings
from tests.helpers_e2e import OpenApiChecker
from translation_service.api.compare import CompareRequest
from translation_service.api.glossary import ConfirmRequest, EntryCreate, EntryUpdate
from translation_service.main import create_app
from translation_service.openapi import OPERATIONS, SCHEMA_EXAMPLES, TAGS
from translation_service.schemas import TranslateRequest, TransliterateRequest


@pytest.fixture(scope="module")
def document() -> dict:
    return create_app(make_settings()).openapi()


def test_every_operation_has_a_tag_a_summary_and_a_description(document):
    tag_names = {tag["name"] for tag in TAGS}
    for path, operations in document["paths"].items():
        for method, operation in operations.items():
            where = f"{method.upper()} {path}"
            assert (method, path) in OPERATIONS, f"{where} has no entry in OPERATIONS"
            assert operation["tags"][0] in tag_names, where
            assert len(operation["summary"]) > 0, where
            assert len(operation.get("description", "")) > 0 or (method, path) in {
                ("get", "/health"), ("get", "/ready"), ("get", "/v1/glossary/entries/{entry_id}")}, f"{where} has no description"


def test_the_operations_table_names_only_routes_that_exist(document):
    for method, path in OPERATIONS:
        assert method in document["paths"].get(path, {}), f"OPERATIONS names {method.upper()} {path}, which is not a route"


def test_every_tag_is_used(document):
    used = {operation["tags"][0] for operations in document["paths"].values() for operation in operations.values()}
    assert used == {tag["name"] for tag in TAGS}


def test_every_example_fits_the_schema_it_is_attached_to(document):
    checker = OpenApiChecker(document)
    for name, example in SCHEMA_EXAMPLES.items():
        assert document["components"]["schemas"][name]["example"] == example
        checker.validate({"$ref": f"#/components/schemas/{name}"}, example, where=name)


@pytest.mark.parametrize("model, name", [
    (TranslateRequest, "TranslateRequest"), (TransliterateRequest, "TransliterateRequest"), (CompareRequest, "CompareRequest"),
    (EntryCreate, "EntryCreate"), (EntryUpdate, "EntryUpdate"), (ConfirmRequest, "ConfirmRequest")])
def test_every_request_example_is_accepted_by_the_real_model(model, name):
    model.model_validate(SCHEMA_EXAMPLES[name])


def test_the_validation_error_schema_does_not_promise_input_or_ctx(document):
    assert set(document["components"]["schemas"]["ValidationError"]["properties"]) == {"loc", "msg", "type"}


def test_the_introduction_describes_authentication_and_errors(document):
    description = document["info"]["description"]
    for needle in ("Authorization: Bearer", "X-Tenant-Id", "X-Request-ID", "502"):
        assert needle in description


def test_the_security_schemes_are_documented_and_only_health_and_ready_are_open(document):
    assert set(document["components"]["securitySchemes"]) == {"ServiceToken", "TenantId"}
    for path, operations in document["paths"].items():
        for operation in operations.values():
            expected = [] if path in ("/health", "/ready") else [{"ServiceToken": [], "TenantId": []}]
            assert operation["security"] == expected, path
