"""
The OpenAPI document, written for the people who read it: the public API reference is rendered from it.

Besides what FastAPI derives from the routes, `install` adds here:
- the introduction (authentication, conventions, errors), the tag groups and a summary and description for every operation;
- the error answers the routes really give: FastAPI documents only the 422 of its own request validation (a list of problems), but this
  service also answers with a plain `{"detail": "<message>"}` for everything it raises itself (auth, limits, a refused provider or model,
  glossary rules, outages), so a client generated from the document would fail to parse them;
- the validation error schema as the service really returns it (no `input` and no `ctx`);
- an example for the main request and response schemas (tests/test_openapi_docs.py checks that each example fits its schema).

The texts live in this module, not in the route decorators, so the API modules stay about behaviour; the test fails when a route has no
entry here.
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
    if path in ("/v1/translate", "/v1/transliterate", "/v1/transliterate-translate", "/v1/detect-language", "/v1/compare"):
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


INFO_DESCRIPTION = """\
TaaS translates and transliterates short texts between Indian languages and English through Bhashini, translates Romanized text (an
Indian language written in Latin letters) in one call, guesses the language of a text, and lets a team keep a glossary of corrections for
words a model is known to translate wrongly. It never stores the text you send.

## Authentication

Every call under `/v1` needs two headers:

- `Authorization: Bearer svc_<token>`: the token of the **calling service**, shown once when the service is created.
- `X-Tenant-Id: <tenant>`: the **tenant** the call is made for. The calling service must have been granted that tenant.

`/health` and `/ready` need no headers.

## Conventions

- Requests and responses are JSON (UTF-8). Every item you send has an `id` of your choosing; it comes back unchanged, so you can match
  results to inputs.
- A request is answered with **200 even when some items failed**: each item carries its own `status` (`ok`, `failed` or `needs_review`)
  and, when it failed, an `error` with a `kind` (`auth`, `bad_request`, `service`, `quota`). Only a failure of the whole call is an
  HTTP error.
- Every response has an `X-Request-ID` header (`req_...`). You may send your own `X-Request-ID` header, or `trace.caller_trace_id` in the
  body; it is stored as `caller_trace_id` and appears in the logs, so one call can be followed across systems.
- The size limits (items per request, characters per text, request size) are configurable: `GET /v1/providers` returns the active ones.

## Errors

Every error is `{"detail": "<message>"}`, except a request that fails validation (HTTP 422), whose `detail` is either a list of problems
(`loc`, `msg`, `type`) or, for rules the service checks itself, one message. The statuses are 400 (missing `X-Tenant-Id`), 401, 403, 404,
409 (a glossary change that is refused), 413 (body too large), 422, 429 (rate limit; see `Retry-After`), 502 (the provider failed for
the whole call) and 503 (provider quota, glossary or database unavailable).
"""

SECURITY_SCHEMES = {
    "ServiceToken": {
        "type": "http", "scheme": "bearer",
        "description": "The token of the calling service (`svc_...`), shown once when the service is created. Send it as "
                       "`Authorization: Bearer svc_<token>`."},
    "TenantId": {
        "type": "apiKey", "in": "header", "name": "X-Tenant-Id",
        "description": "The tenant the call is made for. The calling service must have been granted this tenant."},
}

TAGS = [
    {"name": "Translate", "description": "Translate and transliterate texts. The provider and model are chosen in each request."},
    {"name": "Detect language",
     "description": "Guess the language of a text. **The guess is not reliable enough to act on without a check**: the available models "
                    "disagree with each other, so read the confidence and send low-confidence texts to a person."},
    {"name": "Providers", "description": "What this deployment can do: providers, models, languages and limits."},
    {"name": "Glossary",
     "description": "Corrections for words a model translates wrongly, and their export in the Bhashini glossary template."},
    {"name": "Compare", "description": "Side-by-side output of several providers or models, for quality checks (switched off by default)."},
    {"name": "Requests", "description": "Look up what happened to one call."},
    {"name": "Operations", "description": "Liveness and readiness, for load balancers and orchestrators."},
]

# (method, path) -> (tag, summary, description). A route without an entry fails tests/test_openapi_docs.py.
OPERATIONS: dict[tuple[str, str], tuple[str, str, str]] = {
    ("post", "/v1/translate"): (
        "Translate", "Translate texts",
        "Translates the `items` from `source_language` into `target_language` (English by default) with the `provider` and `model` of the "
        "request. Both must be given together; when they are omitted the deployment's default for translation is used, and when it has "
        "none the request is refused.\n\nThe answer is 200 even when some items fail: each result has its own `status`. A text longer "
        "than the limit fails on its own without a provider call. The call is answered with 502 or 503 only when the provider failed for "
        "the whole call.\n\n"
        "**Glossary.** With `options.glossary` set to `flag` or `replace` and `target_language` `en`, the tenant's glossary entries that "
        "are `ready`, `sent` or `accepted` are applied to the output: `flag` marks an item that does not contain the expected English "
        "word as `needs_review`; `replace` also swaps a wrong word that was recorded for that term. See the Glossary guide."),
    ("post", "/v1/transliterate"): (
        "Translate", "Transliterate texts",
        "Converts the spelling of each text from one language or script to another without translating it, for example a name written in "
        "Latin letters (`en`) into Kannada script (`kn`). It works like `/v1/translate`, with a transliteration model, and has no glossary "
        "option."),
    ("post", "/v1/transliterate-translate"): (
        "Translate", "Translate Romanized text",
        "For text in an Indian language written in Latin letters, such as `nanage shikshaka aagabeku` (Kannada). Each text is first "
        "spelled in the language's own script and then translated into `target_language` (English by default), in one provider call. "
        "`source_language` is the language of the text (`kn`), never `en`. `model` is the translation model and `transliteration_model` "
        "the model that does the spelling; `provider`, `model` and `transliteration_model` are given together, or all left out to use "
        "the deployment's defaults.\n\nEvery result has `text` (the translation) and `transliterated_text` (the native-script spelling "
        "in between), so a person can see where a wrong translation came from.\n\n"
        "Only a provider that can do both steps may be used (Bhashini); Google has no transliteration and is refused with 422. With "
        "`options.glossary` set and `target_language` `en`, the glossary is matched against the native-script spelling."),
    ("post", "/v1/detect-language"): (
        "Detect language", "Detect the language of texts",
        "Returns, for each text, up to `top_k` (1 to 5, default 1) guesses of its language, best first: the language code, the script "
        "(ISO 15924, for example `Latn` for Latin letters or `Knda` for Kannada) and a confidence between 0 and 1.\n\n"
        "**Treat the answer as a guess.** The detection models of Bhashini disagree with each other: on Romanized text or short answers "
        "they are often wrong, and a confidence is not a promise. Use the confidence, ask for several guesses with `top_k`, and have a "
        "person look at what is uncertain. The script is the provider's value when it gives one and otherwise is read from the letters of "
        "the text. Language codes are the provider's own; Google's `mni-Mtei` is returned as `mni`. The call needs `provider` and `model` "
        "together unless the deployment sets a detection default."),
    ("post", "/v1/compare"): (
        "Compare", "Compare providers side by side",
        "Runs the same `items` through two to four provider and model pairs and returns every output next to each other. A pair that fails "
        "does not stop the others. Available only when the deployment sets `ENABLE_COMPARE=true`; otherwise the answer is 404. The "
        "glossary is not applied."),
    ("get", "/v1/providers"): (
        "Providers", "List providers, models, languages and limits",
        "Returns the providers this deployment has switched on, for each the models of the translation, transliteration and detection "
        "tasks (with the language codes each supports, where the provider lists them), whether it can serve `/v1/transliterate-translate`, "
        "the default provider and model per task, and the active limits."),
    ("get", "/v1/glossary/entries"): (
        "Glossary", "List glossary entries",
        "Lists the calling tenant's entries in a fixed order (English term without regard to case, then language, native term "
        "and id), with paging (`limit`, `offset`) and the filters `status`, `language` and `q` (a search in the English and the "
        "native term)."),
    ("post", "/v1/glossary/entries"): (
        "Glossary", "Create a glossary entry",
        "Adds an entry in the status `draft`: an English term, its equivalent in one language, and optionally the English words that are "
        "also correct (`also_ok`) and the wrong English words the provider is known to produce (`wrong_english`). A draft never changes "
        "an output; move it to `ready` once a person has reviewed it. A duplicate answers 409."),
    ("get", "/v1/glossary/entries/{entry_id}"): ("Glossary", "Get one glossary entry", "Returns one entry of the calling tenant."),
    ("patch", "/v1/glossary/entries/{entry_id}"): (
        "Glossary", "Change a glossary entry",
        "Changes the note, the terms or the status of an entry. Allowed status moves: draft to ready or rejected; ready to draft or "
        "rejected; sent to accepted or rejected; rejected to draft. `sent` is reached only by confirming an export. The terms can be "
        "edited only while the entry is `draft` or `rejected`; any other change is refused with 409."),
    ("delete", "/v1/glossary/entries/{entry_id}"): (
        "Glossary", "Delete a glossary entry", "Deletes an entry that is still `draft` or `rejected`; any other entry answers 409."),
    ("get", "/v1/glossary/export"): (
        "Glossary", "Export entries in the Bhashini glossary template format",
        "Returns the entries as a spreadsheet (`xlsx`, the default), `csv` or `json` in the layout of the Bhashini glossary template: one "
        "row per English term and one column per language. The `X-Export-Id` header (and `export_id` in the JSON form) identifies the "
        "export so it can be confirmed after it has been sent. Cells that start with `=`, `+`, `-` or `@` are neutralised against "
        "spreadsheet formula injection."),
    ("post", "/v1/glossary/export/confirm"): (
        "Glossary", "Mark an export as sent",
        "Moves the `ready` entries of the given export to `sent`. Only the latest export of an entry can be confirmed: an entry changed "
        "since, or a later export with different content or a different filter, replaces its export id. Exporting unchanged entries "
        "again with the same filter gives the same id, so that download can still be confirmed. Confirming twice confirms nothing "
        "the second time."),
    ("get", "/v1/requests/{request_id}"): ("Requests", "What happened to one call", ""),
    ("get", "/health"): ("Operations", "Liveness: the process is up", ""),
    ("get", "/ready"): ("Operations", "Readiness: the database is reachable and migrated, and a provider is configured", ""),
}


def _example_translate_request() -> dict[str, Any]:
    return {
        "provider": "bhashini", "model": "bhashini/bodhan/Indic-trans-v4", "source_language": "kn", "target_language": "en",
        "items": [{"id": "response-17:3", "text": "ನಾನು ಶಿಕ್ಷಕನಾಗಲು ಬಯಸುತ್ತೇನೆ"}, {"id": "response-17:4", "text": "ವ್ಯವಸಾಯ"}],
        "options": {"glossary": "replace"}, "trace": {"caller_trace_id": "batch-2026-12-19-0042"},
    }


def _example_translate_response() -> dict[str, Any]:
    request = _example_translate_request()
    return {
        "request_id": "req_01MA7JSF8R9ZFDAC91XNF6E9D4", "provider": "bhashini", "model": "bhashini/bodhan/Indic-trans-v4",
        "source_language": "kn", "target_language": "en",
        "results": [
            {"id": "response-17:3", "status": "ok", "text": "I want to become a teacher", "corrected": False, "glossary": []},
            {"id": "response-17:4", "status": "ok", "text": "Farming", "corrected": True,
             "glossary": [{"entry_id": "0b0e3c5e-6a53-4c58-9d1a-6d0f7a3c9d11", "term": "farming", "action": "replaced",
                           "from": "Business", "to": "Farming"}]},
        ],
        "usage": {"items": 2, "chars": sum(len(item["text"]) for item in request["items"]), "failed": 0},
        "glossary": {"version": "2026-12-19T10:15:02.114233Z-3fa91c07", "applied": 1, "flagged": 0},
    }


def _example_entry() -> dict[str, Any]:
    return {
        "id": "0b0e3c5e-6a53-4c58-9d1a-6d0f7a3c9d11", "english_term": "farming", "language": "kn", "native_term": "ವ್ಯವಸಾಯ",
        "also_ok": ["agriculture", "cultivation"], "wrong_english": ["business"], "note": "The model returns business",
        "status": "ready", "export_id": None, "created_at": "2026-12-19T09:58:40.120000Z", "updated_at": "2026-12-19T10:02:11.480000Z",
        "sent_at": None,
    }


def _example_compare_request() -> dict[str, Any]:
    return {
        "task": "translate", "source_language": "kn", "target_language": "en",
        "items": [{"id": "a", "text": "ವ್ಯವಸಾಯ"}],
        "targets": [{"provider": "bhashini", "model": "bhashini/bodhan/Indic-trans-v4"},
                    {"provider": "bhashini", "model": "bhashini/iiith/nmt-all"}],
    }


SCHEMA_EXAMPLES: dict[str, Any] = {
    "TranslateRequest": _example_translate_request(),
    "TransliterateRequest": {
        "provider": "bhashini", "model": "ai4bharat/indicxlit--cpu-fsv2", "source_language": "en", "target_language": "kn",
        "items": [{"id": "place-1", "text": "Mysuru"}],
    },
    "TaskResponse": _example_translate_response(),
    "TransliterateTranslateRequest": {
        "provider": "bhashini", "model": "bhashini/bodhan/Indic-trans-v4", "transliteration_model": "ai4bharat/indicxlit--cpu-fsv2",
        "source_language": "kn", "target_language": "en",
        "items": [{"id": "response-18:1", "text": "nanage shikshaka aagabeku"}], "options": {"glossary": "off"},
    },
    "TransliterateTranslateResponse": {
        "request_id": "req_01MAA4XQ7N2H5B8D0F3J6K9M1P", "provider": "bhashini", "model": "bhashini/bodhan/Indic-trans-v4",
        "transliteration_model": "ai4bharat/indicxlit--cpu-fsv2", "source_language": "kn", "target_language": "en",
        "results": [{"id": "response-18:1", "status": "ok", "text": "I want to be a teacher.",
                     "transliterated_text": "ನನಗೆ ಶಿಕ್ಷಕ ಆಗಬೇಕು", "corrected": False, "glossary": []}],
        "usage": {"items": 1, "chars": 25, "failed": 0}, "glossary": {"applied": 0, "flagged": 0},
    },
    "DetectLanguageRequest": {
        "provider": "bhashini", "model": "bhashini/iiiith/indic-lang-detection-all", "top_k": 1,
        "items": [{"id": "response-19:1", "text": "ನನಗೆ ಶಿಕ್ಷಕ ಆಗಬೇಕು"}, {"id": "response-19:2", "text": "nanage shikshaka aagabeku"}],
    },
    "DetectLanguageResponse": {
        "request_id": "req_01MAA4Y0C4E6G8J1L3N5Q7S9V2", "provider": "bhashini", "model": "bhashini/iiiith/indic-lang-detection-all",
        "results": [
            {"id": "response-19:1", "status": "ok", "predictions": [{"language": "kn", "script": "Knda", "confidence": 0.9978}]},
            {"id": "response-19:2", "status": "ok", "predictions": [{"language": "unknown", "script": "Latn", "confidence": 0.86}]}],
        "usage": {"items": 2, "chars": 43, "failed": 0},
    },
    "CompareRequest": _example_compare_request(),
    "CompareResponse": {
        "request_id": "req_01MA7K0B2Y6N4Q8V0W3E5R7T9Z", "task": "translate", "source_language": "kn", "target_language": "en",
        "results": [{"id": "a", "outputs": [
            {"provider": "bhashini", "model": "bhashini/bodhan/Indic-trans-v4", "status": "ok", "text": "Business"},
            {"provider": "bhashini", "model": "bhashini/iiith/nmt-all", "status": "ok", "text": "Agriculture"}]}],
        "targets": [{"provider": "bhashini", "model": "bhashini/bodhan/Indic-trans-v4", "ok": 1, "failed": 0},
                    {"provider": "bhashini", "model": "bhashini/iiith/nmt-all", "ok": 1, "failed": 0}],
    },
    "EntryCreate": {"english_term": "farming", "language": "kn", "native_term": "ವ್ಯವಸಾಯ", "also_ok": ["agriculture", "cultivation"],
                    "wrong_english": ["business"], "note": "The model returns business"},
    "EntryUpdate": {"status": "ready"},
    "EntryOut": _example_entry(),
    "EntryPage": {"items": [_example_entry()], "total": 1, "limit": 50, "offset": 0},
    "ConfirmRequest": {"export_id": "6c1f6a1e-2f6b-5a0d-8f0e-0b9a6d6c2f10"},
    "ConfirmResponse": {"export_id": "6c1f6a1e-2f6b-5a0d-8f0e-0b9a6d6c2f10", "confirmed": 1},
    "ErrorDetail": {"detail": "Service is not authorised to act on behalf of tenant 'mitra'."},
}


def _enrich(schema: dict[str, Any]) -> dict[str, Any]:
    info = schema.setdefault("info", {})
    info["title"] = "TaaS: Translation as a Service"
    info["summary"] = "Translate and transliterate Indian-language text, with tenant auth and a glossary of corrections."
    info["description"] = INFO_DESCRIPTION
    info["license"] = {"name": "MIT", "url": "https://github.com/ELEVATE-Project/TaaS/blob/main/LICENSE"}
    info["contact"] = {"name": "ELEVATE, Education Leadership Platform by ShikshaLokam", "url": "https://github.com/ELEVATE-Project/TaaS"}
    schema["tags"] = TAGS
    for path, operations in schema.get("paths", {}).items():
        for method, operation in operations.items():
            documented = OPERATIONS.get((method, path))
            if documented is None:
                continue
            tag, summary, description = documented
            operation["tags"] = [tag]
            operation["summary"] = summary
            if len(description) > 0:
                operation["description"] = description
    components = schema.setdefault("components", {})
    components["securitySchemes"] = SECURITY_SCHEMES
    for path, operations in schema.get("paths", {}).items():
        for operation in operations.values():
            operation["security"] = [{"ServiceToken": [], "TenantId": []}] if path.startswith("/v1/") else []
    schemas = components.get("schemas", {})
    for name, example in SCHEMA_EXAMPLES.items():
        if name in schemas:
            schemas[name]["example"] = example
    # the service answers 422 without the caller's `input` and without `ctx` (main.py), so the schema must not promise them
    if "ValidationError" in schemas:
        schemas["ValidationError"]["properties"] = {key: value for key, value in schemas["ValidationError"]["properties"].items()
                                                    if key in ("loc", "msg", "type")}
    return schema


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
    return _enrich(schema)


def install(app: FastAPI) -> None:
    def custom_openapi() -> dict[str, Any]:
        if app.openapi_schema is None:
            app.openapi_schema = document_errors(get_openapi(
                title=app.title, version=app.version, description=app.description, routes=app.routes))
        return app.openapi_schema

    app.openapi = custom_openapi  # type: ignore[method-assign]
