"""
The OpenAPI document, with the error answers the routes really give.

FastAPI documents only the 422 of its own request validation (a list of problems). This service also answers with a plain
`{"detail": "<message>"}` for everything it raises itself (auth, limits, a refused provider or model, glossary rules, outages), so a client
generated from the document would fail to parse them. `install` replaces `app.openapi` with a version that documents those answers.
"""
from __future__ import annotations

from typing import Any

from fastapi import FastAPI
from fastapi.openapi.utils import get_openapi

ERROR_SCHEMA_NAME = "ErrorDetail"
_ERROR_REF = {"$ref": f"#/components/schemas/{ERROR_SCHEMA_NAME}"}

_COMMON = {
    "400": "A required header is missing (X-Tenant-Id).",
    "401": "Missing, malformed or unknown bearer token.",
    "403": "The calling service may not act for this tenant.",
    "413": "The request body is larger than MAX_REQUEST_BYTES.",
    "429": "Rate limit exceeded for the calling service (Retry-After says when to retry).",
    "503": "The database is unavailable.",
}
_PROVIDER_CALLS = {
    "502": "The provider failed for the whole call (outage or rejected credentials), or the request deadline passed.",
    "503": "The provider's quota is exhausted, the glossary is unavailable, or the database is unavailable.",
}
_NOT_FOUND = "Not found (also: another tenant's resource, or a disabled endpoint)."
_CONFLICT = "The change is refused: a duplicate, a status move that is not allowed, or an edit of a reviewed entry."


def _extra_for(path: str, method: str) -> dict[str, str]:
    extra: dict[str, str] = {}
    if path in ("/v1/translate", "/v1/transliterate", "/v1/compare"):
        extra.update(_PROVIDER_CALLS)
    if path == "/v1/compare":
        extra["404"] = _NOT_FOUND
    if path.startswith("/v1/glossary/entries/") or path == "/v1/glossary/export/confirm" or path.startswith("/v1/requests/"):
        extra["404"] = _NOT_FOUND
    if path == "/v1/glossary/entries" and method == "post":
        extra["409"] = _CONFLICT
    if path.startswith("/v1/glossary/entries/") and method in ("patch", "delete"):
        extra["409"] = _CONFLICT
    return extra


def document_errors(schema: dict[str, Any]) -> dict[str, Any]:
    schema.setdefault("components", {}).setdefault("schemas", {})[ERROR_SCHEMA_NAME] = {
        "title": ERROR_SCHEMA_NAME, "type": "object", "required": ["detail"],
        "properties": {"detail": {"type": "string"}},
    }
    for path, operations in schema.get("paths", {}).items():
        if not path.startswith("/v1/"):
            continue
        for method, operation in operations.items():
            responses = operation.setdefault("responses", {})
            for status, text in {**_COMMON, **_extra_for(path, method)}.items():
                responses[status] = {"description": text, "content": {"application/json": {"schema": _ERROR_REF}}}
            unprocessable = responses.get("422")
            if unprocessable is not None:
                validation = unprocessable["content"]["application/json"]["schema"]
                unprocessable["description"] = "Invalid request: a list of problems, or one message for a rule the service itself checks."
                unprocessable["content"]["application/json"]["schema"] = {"oneOf": [validation, _ERROR_REF]}
    return schema


def install(app: FastAPI) -> None:
    def custom_openapi() -> dict[str, Any]:
        if app.openapi_schema is None:
            app.openapi_schema = document_errors(get_openapi(
                title=app.title, version=app.version, description=app.description, routes=app.routes))
        return app.openapi_schema

    app.openapi = custom_openapi  # type: ignore[method-assign]
