"""The text of the OpenAPI document (the public API reference is rendered from it): operations are described, examples are true."""
from __future__ import annotations

import pytest

from tests.conftest import make_settings
from tests.helpers_e2e import OpenApiChecker
from translation_service.api.compare import CompareRequest
from translation_service.api.glossary import ConfirmRequest, EntryCreate, EntryUpdate
from translation_service.main import create_app
from translation_service.openapi import OPERATIONS, SCHEMA_EXAMPLES, TAGS
from translation_service.schemas import (
    DetectLanguageRequest,
    DetectLanguageResponse,
    TranslateRequest,
    TransliterateRequest,
    TransliterateTranslateRequest,
    TransliterateTranslateResponse,
)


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
    (EntryCreate, "EntryCreate"), (EntryUpdate, "EntryUpdate"), (ConfirmRequest, "ConfirmRequest"),
    (TransliterateTranslateRequest, "TransliterateTranslateRequest"), (DetectLanguageRequest, "DetectLanguageRequest")])
def test_every_request_example_is_accepted_by_the_real_model(model, name):
    model.model_validate(SCHEMA_EXAMPLES[name])


@pytest.mark.parametrize("model, name", [
    (TransliterateTranslateResponse, "TransliterateTranslateResponse"), (DetectLanguageResponse, "DetectLanguageResponse")])
def test_every_response_example_is_accepted_by_the_real_model_and_round_trips(model, name):
    parsed = model.model_validate(SCHEMA_EXAMPLES[name])
    assert parsed.model_dump(mode="json", exclude_none=True, by_alias=True) == SCHEMA_EXAMPLES[name]


@pytest.mark.parametrize("method, path, request_schema, response_schema, tag", [
    ("post", "/v1/transliterate-translate", "TransliterateTranslateRequest", "TransliterateTranslateResponse", "Translate"),
    ("post", "/v1/detect-language", "DetectLanguageRequest", "DetectLanguageResponse", "Detect language"),
])
def test_the_new_operations_are_documented_with_their_models_examples_and_provider_errors(document, method, path, request_schema,
                                                                                         response_schema, tag):
    operation = document["paths"][path][method]
    assert operation["tags"] == [tag]
    assert operation["requestBody"]["content"]["application/json"]["schema"] == {"$ref": f"#/components/schemas/{request_schema}"}
    assert operation["responses"]["200"]["content"]["application/json"]["schema"] == {"$ref": f"#/components/schemas/{response_schema}"}
    for status in ("422", "502", "503"):
        assert status in operation["responses"], f"{path} does not document {status}"
    assert request_schema in SCHEMA_EXAMPLES and response_schema in SCHEMA_EXAMPLES
    assert document["components"]["schemas"][request_schema]["example"] == SCHEMA_EXAMPLES[request_schema]


def test_the_detection_documentation_says_up_front_that_the_answer_is_a_guess(document):
    description = document["paths"]["/v1/detect-language"]["post"]["description"]
    assert "Treat the answer as a guess" in description
    tag = next(tag for tag in document["tags"] if tag["name"] == "Detect language")
    assert "not reliable" in tag["description"]


def test_the_transliterate_translate_documentation_names_the_provider_limit_and_the_two_texts(document):
    description = document["paths"]["/v1/transliterate-translate"]["post"]["description"]
    for needle in ("transliterated_text", "Google", "422", "native-script"):
        assert needle in description


def test_the_provider_listing_documents_detection_and_the_combined_call_flag(document):
    schemas = document["components"]["schemas"]
    assert "transliterate_translate" in schemas["ProviderInfo"]["properties"]
    assert "detection" in schemas["Defaults"]["properties"]
    assert schemas["DetectLanguageRequest"]["properties"]["top_k"]["minimum"] == 1
    assert schemas["DetectLanguageRequest"]["properties"]["top_k"]["maximum"] == 5
    assert schemas["DetectLanguageRequest"]["properties"]["top_k"]["default"] == 1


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
