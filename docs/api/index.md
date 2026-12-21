# API guide

This page explains how to call TaaS and shows a request and a real response for every endpoint. The [API reference](reference.md) lists
every field and schema, generated from the service's OpenAPI description.

## Base URL and formats

TaaS is a plain HTTP service. The base URL is wherever you deployed it (`http://localhost:8000` when you run it as in
[Getting started](../getting-started.md)); the examples use `$TAAS` for it. It speaks plain HTTP, so run it behind a TLS-terminating proxy or load
balancer in production.

- Requests and responses are JSON in UTF-8, except the glossary export, which can be a file.
- Send `Content-Type: application/json` with a body.
- Unknown fields in a request body are refused with `422`.
- The examples below are shown indented; the service sends compact JSON. Set these variables to run them:

```bash
export TAAS=http://localhost:8000
export TOKEN=<your-token>
export TENANT=demo
```

The texts in the responses (`"I like to study"`, `"Business"`) are what the Bhashini model returned when these examples were produced. Field
names and shapes are exact; the wording of a translation depends on the model.

## Endpoints at a glance

| Method | Path | Purpose | Needs auth |
|---|---|---|---|
| POST | `/v1/translate` | Translate a list of texts | yes |
| POST | `/v1/transliterate` | Transliterate a list of texts | yes |
| POST | `/v1/transliterate-translate` | Translate Romanized text (an Indian language in Latin letters) in one call | yes |
| POST | `/v1/detect-language` | Guess the language of each text (**a guess, not a fact**: see the warning below) | yes |
| GET | `/v1/providers` | Providers, models, languages, defaults and limits of this deployment | yes |
| POST | `/v1/compare` | Run the same texts through several models (off unless `ENABLE_COMPARE`) | yes |
| POST | `/v1/glossary/entries` | Create a glossary entry | yes |
| GET | `/v1/glossary/entries` | List entries | yes |
| GET | `/v1/glossary/entries/{id}` | Read one entry | yes |
| PATCH | `/v1/glossary/entries/{id}` | Change an entry or its status | yes |
| DELETE | `/v1/glossary/entries/{id}` | Delete a draft or rejected entry | yes |
| GET | `/v1/glossary/export` | Export entries as xlsx, csv or json | yes |
| POST | `/v1/glossary/export/confirm` | Mark an export as sent | yes |
| GET | `/v1/requests/{request_id}` | Metadata of one earlier call | yes |
| GET | `/health` | Liveness | no |
| GET | `/ready` | Readiness | no |

Outside production (`ENV` is not `prod`) the service also serves interactive pages at `/docs` and `/redoc`, and the OpenAPI description at
`/openapi.json`, without authentication. In production those three paths do not exist (`404`).

## Authentication

Every `/v1` endpoint needs two headers:

| Header | Value | Meaning |
|---|---|---|
| `Authorization` | `Bearer svc_<token>` | The calling service. The token is shown once when the service is created |
| `X-Tenant-Id` | the tenant id, for example `demo` | The tenant the call is made for. The service must have been granted it |

The `Bearer` scheme is case-insensitive; the header must be exactly the scheme, one space and the token. The checks run in this order, and each
one answers with its own status and text:

| Check | Status | `detail` |
|---|---|---|
| `Authorization` is missing, or is not `Bearer <token>` | 401 | `Missing or malformed Authorization header.` |
| The token is unknown, or its service is switched off | 401 | `Invalid bearer token.` |
| `X-Tenant-Id` is missing or blank | 400 | `Missing X-Tenant-Id header.` |
| The tenant does not exist, is switched off, or is not granted to the service | 403 | `Service is not authorised to act on behalf of tenant '<id>'.` |

An unknown token and an inactive service give the same `401`, and an unknown tenant, an inactive tenant and an ungranted tenant give the same
`403`, so neither tokens nor tenant ids can be guessed. A body that is not valid JSON is refused with `422` before the headers are checked.

`GET /health` and `GET /ready` need no headers.

## Conventions

**Language codes.** Two or three letters, optionally followed by up to three sub-tags (`kn`, `hi`, `mni`, `en-IN`), at most 35
characters. The code must be one the chosen model supports: see [Providers and models](../providers.md). `target_language` defaults to `en`.
A request whose source and target are the same language is refused.

**Items.** A task request carries `items`, a list of `{"id": ..., "text": ...}`.

- `id`: 1 to 200 characters, chosen by you, unique in the request, no leading or trailing spaces, no control characters (tab and line breaks aside). It is echoed back.
- `text`: not empty or blank (zero-width characters do not count as content), no control characters other than tab, line feed and carriage return, valid Unicode.
- At least one item, at most `MAX_ITEMS_PER_REQUEST` (default 200).
- A text longer than `MAX_TEXT_CHARS` (default 5000) does not fail the request: that one item comes back `failed` with `bad_request`.

**Provider and model.** `provider` and `model` are sent together. If you omit both, the deployment's default for the task is used. If it has
none, the request is refused with `422`.

**Results.** A task answer has one result per item, in the order you sent them. Fields that do not apply are left out (a failed item has no
`text`; a result without a glossary action has an empty `glossary` list).

**Partial failure.** `200` does not mean that every item worked. Check each result's `status`, or `usage.failed`.

## Limits

| Limit | Default | Setting | What happens above it |
|---|---|---|---|
| Items per request | 200 | `MAX_ITEMS_PER_REQUEST` | `422` for the whole request |
| Characters per text | 5000 | `MAX_TEXT_CHARS` | that item fails with `bad_request`, no provider call |
| Request body | 8 MiB (8,388,608 bytes) | `MAX_REQUEST_BYTES` | `413` |
| Time for one request | 120 seconds | `REQUEST_TIMEOUT_SECONDS` | unfinished items fail with `service`; if nothing finished, `502` |
| Compare: items and targets | 20 and 4 | `COMPARE_MAX_ITEMS`, `COMPARE_MAX_TARGETS` | `422` |
| Glossary terms and words | 100 characters | `GLOSSARY_MAX_TERM_CHARS` | `422` |
| Requests per minute per calling service | off | `RATE_LIMIT_PER_MINUTE` | `429` |

`GET /v1/providers` reports the first three as they are configured in the deployment you are talking to. A client that escapes non-ASCII
characters in its JSON (Python's `json.dumps` does by default) sends 6 bytes per Indic character, so a full batch can be about 6 MB.

## Errors

A whole-request problem is an HTTP error with a JSON body `{"detail": "<message>"}`. The exception is a body that fails validation (422), whose
`detail` is a list. A problem with one text is not an HTTP error: it is a `failed` item inside a `200` answer (see
[Partial results](../how-it-works.md#partial-results)). Error messages never contain request text, tokens or provider response bodies.

| Status | When | `detail` |
|---|---|---|
| 400 | `X-Tenant-Id` is missing or blank | `Missing X-Tenant-Id header.` |
| 401 | `Authorization` is missing or malformed | `Missing or malformed Authorization header.` |
| 401 | The token is unknown or its service is inactive | `Invalid bearer token.` |
| 403 | The tenant is unknown, inactive or not granted to the service | `Service is not authorised to act on behalf of tenant '<id>'.` |
| 404 | A resource does not exist or belongs to another tenant: glossary entry (`Glossary entry not found.`), export (`Export not found.`), request record (`Request not found.`); `/v1/compare` while it is off (`Not found.`); any path that does not exist (`Not Found`) | the text shown |
| 405 | Wrong method for a path | `Method Not Allowed` |
| 409 | A glossary change is refused: duplicate entry, a status move that is not allowed, editing the terms of a reviewed entry, deleting an entry that is not a draft or rejected one | says which, see [Glossary](../glossary.md#when-the-api-answers-409) |
| 413 | The body is larger than `MAX_REQUEST_BYTES` (checked first, on every path, by `Content-Length` and by the bytes actually read) | `Request body too large.` |
| 422 | The body or query is invalid, or a rule the service checks itself fails: unknown provider or model, a language pair the model does not support, too many items, glossary rules | a list `[{"loc": [...], "msg": "...", "type": "..."}]` for a schema problem, or one message string for a service rule (see below) |
| 429 | The rate limit is used up | `Rate limit exceeded.` with a `Retry-After` header |
| 500 | An unexpected error | `Internal server error.` |
| 502 | The provider failed for the whole call after its retries, rejected TaaS's credentials, or the request deadline passed with nothing finished | `provider '<name>' is unavailable: <safe message>` |
| 503 | The provider's quota is exhausted (same message form as 502); the glossary was requested but cannot be read; the database cannot be reached; `GET /ready` when not ready | `provider '<name>' is unavailable: ...`, `The glossary is unavailable; retry, or send the request with options.glossary 'off'.`, `Database unavailable.` |

Both `422` shapes, as returned:

```json
{"detail": [{"loc": ["body", "items"], "msg": "List should have at least 1 item after validation, not 0", "type": "too_short"}]}
```

```json
{"detail": "model 'nope' is not allowed for translation on bhashini"}
```

The list form never echoes the offending input back. Typical single-message `422` texts:

- `provider and model are required (no default is configured for translation)`
- `provider 'google' is not enabled`
- `language pair pa -> en is not supported by model 'bhashini/bodhan/Indic-trans-v4' on bhashini for translation`
- `too many items: 201 (the maximum is 200)`
- `options.glossary applies only when target_language is 'en'`
- `provider 'google' cannot transliterate and translate in one call (it has no transliteration); use bhashini` (see [`/v1/transliterate-translate`](#post-v1transliterate-translate))

`502` and `503` from a provider look like this; the second part names what went wrong (`HTTP 503 (gave up after 4 attempt(s))`,
`HTTP 401`, `network error (ConnectError)`, `request timeout`):

```json
{"detail": "provider 'bhashini' is unavailable: HTTP 503 (gave up after 4 attempt(s))"}
```

A `503` is worth retrying later (an exhausted provider quota, a database or glossary outage). A `502` caused by rejected credentials is not: the operator has to
fix the token.

## Rate limiting

Rate limiting is off unless the operator sets `RATE_LIMIT_PER_MINUTE`. When it is on:

- Each calling service may make that many requests per fixed one-minute window. The count starts once the call has authenticated, so
  rejected calls with an invalid token do not use up a real service's allowance. Over the limit the answer is `429` with
  `{"detail": "Rate limit exceeded."}` and a `Retry-After` header with the seconds to wait.
- Requests whose `Authorization` header is not shaped like `Bearer svc_<token>` share one extra window of 10 times the limit, for everybody together. It slows
  down credential guessing.
- `/health` and `/ready` are never limited.
- The counters live in the memory of each process, so with several workers or containers the real limit is the setting times their number.
  It protects against a runaway caller; it is not a quota system.

```bash
curl -s -i $TAAS/v1/providers -H "Authorization: Bearer $TOKEN" -H "X-Tenant-Id: $TENANT"
```

Headers shortened:

```text
HTTP/1.1 429 Too Many Requests
retry-after: 60
content-type: application/json
x-request-id: req_01MA7MX3JBB5RH363DT8T9C2WA

{"detail":"Rate limit exceeded."}
```

## Request ids and tracing

- Every response from the application carries an `X-Request-ID` header: `req_` followed by a 26-character ULID. TaaS generates it. The same
  id is in the `request_id` field of translate, transliterate and compare answers, and on every log line of the request.
- You may send your own `X-Request-ID` header (1 to 200 printable ASCII characters), or `trace.caller_trace_id` in a translate, transliterate or compare body. It is
  stored as `caller_trace_id`, shown in `GET /v1/requests/{id}` and on the log lines. It never replaces TaaS's id in the response. If both
  are given, the body value wins. A header value that is not valid is ignored without an error; an invalid body value is a `422`.
- A `traceparent` header (same character rules) is added to the log lines. It is not stored in the request record.
- Quote the `request_id` when you report a problem: it finds the log lines of that call.

## POST /v1/translate

Translates a list of texts.

| Field | Type | Required | Meaning |
|---|---|---|---|
| `provider` | string | with `model` | Provider name, for example `bhashini` |
| `model` | string | with `provider` | Model id, for example `bhashini/bodhan/Indic-trans-v4` |
| `source_language` | string | yes | Language code of the texts |
| `target_language` | string | no, default `en` | Language code to translate into |
| `items` | list | yes | `[{"id": "...", "text": "..."}]` |
| `options.glossary` | `off`, `flag`, `replace` | no, default `off` | What the glossary does with the output. Other values than `off` need `target_language` `en` (else `422`) |
| `trace.caller_trace_id` | string | no | Your own id for this call |

```bash
curl -s $TAAS/v1/translate \
  -H "Authorization: Bearer $TOKEN" -H "X-Tenant-Id: $TENANT" -H "X-Request-ID: survey-batch-17" \
  -H "Content-Type: application/json" \
  -d '{
    "provider": "bhashini",
    "model": "bhashini/bodhan/Indic-trans-v4",
    "source_language": "kn",
    "target_language": "en",
    "items": [
      {"id": "a1", "text": "ನನ್ನ ತಂದೆ ವ್ಯವಸಾಯ ಮಾಡುತ್ತಾರೆ"},
      {"id": "a2", "text": "ವ್ಯವಸಾಯ"}
    ]
  }'
```

```json
{
  "request_id": "req_01MA7MX2X81VXGBYNJE8TKJTDE",
  "provider": "bhashini",
  "model": "bhashini/bodhan/Indic-trans-v4",
  "source_language": "kn",
  "target_language": "en",
  "results": [
    {"id": "a1", "status": "ok", "text": "My father does business", "corrected": false, "glossary": []},
    {"id": "a2", "status": "ok", "text": "Business", "corrected": false, "glossary": []}
  ],
  "usage": {"items": 2, "chars": 35, "failed": 0},
  "glossary": {"applied": 0, "flagged": 0}
}
```

Response fields:

| Field | Meaning |
|---|---|
| `request_id` | TaaS's id for this call (also the `X-Request-ID` header) |
| `provider`, `model` | What was used, including a default that was filled in |
| `source_language`, `target_language` | As requested |
| `results[].id` | Your item id |
| `results[].status` | `ok`, `needs_review` or `failed` |
| `results[].text` | The output. Absent when `failed` |
| `results[].error` | `{"kind": ..., "message": ...}`, only when `failed`. Kinds: `bad_request`, `service`, `quota`, `auth` |
| `results[].corrected` | `true` when the glossary changed the text |
| `results[].glossary` | What the glossary did to this item: `{"entry_id", "term", "action": "replaced" or "flagged", "from", "to"}`. `from` and `to` are left out when not known |
| `usage` | `items` sent, `chars` sent (characters of all texts), `failed` items |
| `glossary` | `applied` and `flagged` counts; `version` identifies the set of entries that were used (present only when entries were used) |

### One item fails, the others do not

One text of 5,001 characters in a batch of two. The request is still `200`:

```bash
LONG=$(python3 -c 'print("a" * 5001)')      # a text of 5,001 characters, one more than the default MAX_TEXT_CHARS
curl -s $TAAS/v1/translate \
  -H "Authorization: Bearer $TOKEN" -H "X-Tenant-Id: $TENANT" -H "Content-Type: application/json" \
  -d "{\"provider\": \"bhashini\", \"model\": \"bhashini/iiith/nmt-all\", \"source_language\": \"hi\",
       \"items\": [{\"id\": \"h1\", \"text\": \"मुझे पढ़ना पसंद है\"}, {\"id\": \"h2\", \"text\": \"$LONG\"}]}"
```

```json
{
  "request_id": "req_01MA7MX34JFMM4SE3PAMFG8N9D",
  "provider": "bhashini",
  "model": "bhashini/iiith/nmt-all",
  "source_language": "hi",
  "target_language": "en",
  "results": [
    {"id": "h1", "status": "ok", "text": "I like studying", "corrected": false, "glossary": []},
    {"id": "h2", "status": "failed", "error": {"kind": "bad_request", "message": "text is longer than 5000 characters"}, "corrected": false, "glossary": []}
  ],
  "usage": {"items": 2, "chars": 5019, "failed": 1},
  "glossary": {"applied": 0, "flagged": 0}
}
```

### With the glossary

An entry exists for the Kannada word ವ್ಯವಸಾಯ (`farming`, wrong word `business`) and its status is `ready`. With `"options": {"glossary": "replace"}`:

```bash
curl -s $TAAS/v1/translate \
  -H "Authorization: Bearer $TOKEN" -H "X-Tenant-Id: $TENANT" -H "Content-Type: application/json" \
  -d '{
    "provider": "bhashini",
    "model": "bhashini/bodhan/Indic-trans-v4",
    "source_language": "kn",
    "items": [
      {"id": "a1", "text": "ನನ್ನ ತಂದೆ ವ್ಯವಸಾಯ ಮಾಡುತ್ತಾರೆ"},
      {"id": "a2", "text": "ವ್ಯವಸಾಯ"}
    ],
    "options": {"glossary": "replace"}
  }'
```

```json
{
  "request_id": "req_01MA7MX2ZAX79D1X041FBFSVAF",
  "provider": "bhashini",
  "model": "bhashini/bodhan/Indic-trans-v4",
  "source_language": "kn",
  "target_language": "en",
  "results": [
    {
      "id": "a1", "status": "ok", "text": "My father does farming", "corrected": true,
      "glossary": [{"entry_id": "46d2369c-5ca0-405a-b7b7-afa63523c348", "term": "farming", "action": "replaced", "from": "business", "to": "farming"}]
    },
    {
      "id": "a2", "status": "ok", "text": "Farming", "corrected": true,
      "glossary": [{"entry_id": "46d2369c-5ca0-405a-b7b7-afa63523c348", "term": "farming", "action": "replaced", "from": "Business", "to": "Farming"}]
    }
  ],
  "usage": {"items": 2, "chars": 35, "failed": 0},
  "glossary": {"version": "2026-12-19T17:16:59.237748+00:00-f8f51267", "applied": 2, "flagged": 0}
}
```

With `"glossary": "flag"` the same call leaves the text as the model wrote it and marks both items for review:

```json
{
  "results": [
    {
      "id": "a1", "status": "needs_review", "text": "My father does business", "corrected": false,
      "glossary": [{"entry_id": "46d2369c-5ca0-405a-b7b7-afa63523c348", "term": "farming", "action": "flagged", "from": "business"}]
    },
    {
      "id": "a2", "status": "needs_review", "text": "Business", "corrected": false,
      "glossary": [{"entry_id": "46d2369c-5ca0-405a-b7b7-afa63523c348", "term": "farming", "action": "flagged", "from": "Business"}]
    }
  ],
  "glossary": {"version": "2026-12-19T17:16:59.237748+00:00-f8f51267", "applied": 0, "flagged": 2}
}
```

(The other fields of the answer are as before.) A glossary mode other than `off` with a `target_language` other than `en` is refused:

```json
{"detail": "options.glossary applies only when target_language is 'en'"}
```

## POST /v1/transliterate

Same request as translate, without `options`. The answer has the same shape as a translate answer; its `glossary` fields are always empty.

```bash
curl -s $TAAS/v1/transliterate \
  -H "Authorization: Bearer $TOKEN" -H "X-Tenant-Id: $TENANT" -H "Content-Type: application/json" \
  -d '{
    "provider": "bhashini",
    "model": "ai4bharat/indicxlit--cpu-fsv2",
    "source_language": "en",
    "target_language": "kn",
    "items": [{"id": "n1", "text": "namaste"}]
  }'
```

```json
{
  "request_id": "req_01MA7MX34B15TQQRCMCJZMWTYT",
  "provider": "bhashini",
  "model": "ai4bharat/indicxlit--cpu-fsv2",
  "source_language": "en",
  "target_language": "kn",
  "results": [
    {"id": "n1", "status": "ok", "text": "ನಮಸ್ತೆ", "corrected": false, "glossary": []}
  ],
  "usage": {"items": 1, "chars": 7, "failed": 0},
  "glossary": {"applied": 0, "flagged": 0}
}
```

Sending `options` to this endpoint is a `422` (`Extra inputs are not permitted`).

## POST /v1/transliterate-translate

Translates **Romanized text**: an Indian language written in Latin letters, such as the Kannada `nanage shikshaka aagabeku`. Each text is first
spelled in the language's own script (`ನನಗೆ ಶಿಕ್ಷಕ ಆಗಬೇಕು`) and then translated (`I want to be a teacher.`), in **one provider call**. The answer
carries both, so a person can see where a wrong translation came from.

It is a separate endpoint because only a provider that can do both steps may serve it. Bhashini can. Google has no transliteration, so a request
that names `google` is refused with `422`. `source_language` is the language of the text (`kn`), never `en`.

| Field | Type | Required | Meaning |
|---|---|---|---|
| `provider` | string | with `model` and `transliteration_model` | Provider name, for example `bhashini` |
| `model` | string | with `provider` | The **translation** model, for example `bhashini/bodhan/Indic-trans-v4` |
| `transliteration_model` | string | with `provider` | The model that spells the text in the language's own script, for example `ai4bharat/indicxlit--cpu-fsv2` |
| `source_language` | string | yes | The language of the Romanized text (`kn`, `hi`, ...). Not `en` |
| `target_language` | string | no, default `en` | Language code to translate into. Must differ from `source_language` |
| `items` | list | yes | `[{"id": "...", "text": "..."}]` |
| `options.glossary` | `off`, `flag`, `replace` | no, default `off` | As in `/v1/translate`; needs `target_language` `en`. The entries are matched against the native-script spelling |
| `trace.caller_trace_id` | string | no | Your own id for this call |

`provider`, `model` and `transliteration_model` come together, or all three are left out to use the deployment's defaults (the translation and
the transliteration defaults, which must name the same provider).

```bash
curl -s $TAAS/v1/transliterate-translate \
  -H "Authorization: Bearer $TOKEN" -H "X-Tenant-Id: $TENANT" -H "Content-Type: application/json" \
  -d '{
    "provider": "bhashini",
    "model": "bhashini/bodhan/Indic-trans-v4",
    "transliteration_model": "ai4bharat/indicxlit--cpu-fsv2",
    "source_language": "kn",
    "target_language": "en",
    "items": [{"id": "response-18:1", "text": "nanage shikshaka aagabeku"}]
  }'
```

```json
{
  "request_id": "req_01MAA4XQ7N2H5B8D0F3J6K9M1P",
  "provider": "bhashini",
  "model": "bhashini/bodhan/Indic-trans-v4",
  "transliteration_model": "ai4bharat/indicxlit--cpu-fsv2",
  "source_language": "kn",
  "target_language": "en",
  "results": [
    {"id": "response-18:1", "status": "ok", "text": "I want to be a teacher.", "transliterated_text": "ನನಗೆ ಶಿಕ್ಷಕ ಆಗಬೇಕು", "corrected": false, "glossary": []}
  ],
  "usage": {"items": 1, "chars": 25, "failed": 0},
  "glossary": {"applied": 0, "flagged": 0}
}
```

The answer is the translate answer with two differences. It also names the `transliteration_model`, and each result has `transliterated_text`, the
spelling in the language's own script that `text` was made from. If an item fails, it has an `error` and no `text`, as in
[`/v1/translate`](#one-item-fails-the-others-do-not).

The `422` messages specific to this endpoint:

- `provider 'google' cannot transliterate and translate in one call (it has no transliteration); use bhashini`
- `language kn is not supported by transliteration model '...' on bhashini (it must spell English letters in that language's script)`
- `source_language must be the language of the Romanized text (for example 'kn'), not 'en'`

## POST /v1/detect-language

Guesses the language of each text. For every text you get up to `top_k` guesses, best first, each with a language code, the script and a confidence.

!!! warning "Language detection is not stable"
    **Do not act on a single guess, and do not read a high confidence as proof.** The detection models disagree with each other, and wrong
    answers often come with a high confidence. In our own tests on a handful of invented sentences: Hindi in Devanagari was detected correctly by one
    model and called Bodo (0.92) or Maithili (0.87) by the other two; Romanized Kannada was detected correctly by only one model (1.0) while the
    others said English (1.0 and 0.91); and a short English sentence was called Konkani, with 0.62. The confidence scales differ between models.

    A low confidence is a reason to check a text; a high confidence is not a reason to skip the check. Prefer the `script` (`Latn` against
    `Knda` or `Deva`): it is the most dependable part of the answer, and the language inside Latin script is the weakest. Do not rely on one model, and
    send what matters to a person. The models differ a lot on real answers (numbers on the Providers page); treat every answer as a hint.
    More in [Providers and models](../providers.md#measured-on-real-answers).

| Field | Type | Required | Meaning |
|---|---|---|---|
| `provider` | string | with `model` | Provider name, for example `bhashini` |
| `model` | string | with `provider` | A detection model, for example `bhashini/iiiith/indic-lang-detection-all` |
| `items` | list | yes | `[{"id": "...", "text": "..."}]` |
| `top_k` | integer | no, default `1` | The most guesses to return per text, from 1 to 5. It is an upper limit: each model usually gives only one guess per text, so you may get fewer |
| `trace.caller_trace_id` | string | no | Your own id for this call |

Leave out `provider` and `model` to use the deployment's detection default (`DEFAULT_DETECTION_PROVIDER` and `DEFAULT_DETECTION_MODEL`). Out of the box
there is none, so name them. There is no `source_language` and no `target_language`: the language is what you are asking for.

```bash
curl -s $TAAS/v1/detect-language \
  -H "Authorization: Bearer $TOKEN" -H "X-Tenant-Id: $TENANT" -H "Content-Type: application/json" \
  -d '{
    "provider": "bhashini",
    "model": "bhashini/iiiith/indic-lang-detection-all",
    "top_k": 1,
    "items": [
      {"id": "response-19:1", "text": "ನನಗೆ ಶಿಕ್ಷಕ ಆಗಬೇಕು"},
      {"id": "response-19:2", "text": "nanage shikshaka aagabeku"}
    ]
  }'
```

```json
{
  "request_id": "req_01MAA4Y0C4E6G8J1L3N5Q7S9V2",
  "provider": "bhashini",
  "model": "bhashini/iiiith/indic-lang-detection-all",
  "results": [
    {"id": "response-19:1", "status": "ok", "predictions": [{"language": "kn", "script": "Knda", "confidence": 0.9978}]},
    {"id": "response-19:2", "status": "ok", "predictions": [{"language": "unknown", "script": "Latn", "confidence": 0.86}]}
  ],
  "usage": {"items": 2, "chars": 43, "failed": 0}
}
```

The values above only show the shape of the answer, they are not a measurement. Romanized text often comes back as `unknown`: the model does not recognise the language. A real answer often holds only one guess per text. Response fields:

| Field | Meaning |
|---|---|
| `results[].id` | Your item id |
| `results[].status` | `ok` or `failed` (there is no `needs_review` here) |
| `results[].predictions` | The guesses, best first, at most `top_k` (often just one). Absent when `failed` |
| `predictions[].language` | The language code the provider gave, in lower case (`kn`, `hi`, `en`). Google's `mni-Mtei` is returned as `mni`. Not every code is one that `/v1/translate` accepts |
| `predictions[].script` | The script as an ISO 15924 code: `Latn` (Latin letters), `Knda` (Kannada), `Deva` (Devanagari) and so on. The provider's value when it gives one, otherwise read from the letters of the text. Absent when the text has no letter of a known script |
| `predictions[].confidence` | A number from 0 to 1, whatever scale the model used (one model mixes 0 to 1 with 0 to 100, and TaaS converts). The numbers are comparable in range but **not in meaning** between models, and a high one is not proof that the guess is right |
| `results[].error` | `{"kind": ..., "message": ...}`, only when `failed` |
| `usage` | `items`, `chars` and `failed`, as elsewhere |

An item fails on its own, and the others are still answered, when the provider returns no usable guess for it:

```json
{"id": "response-19:3", "status": "failed", "error": {"kind": "service", "message": "provider returned no language for this text"}}
```

The `422` messages specific to this endpoint: `provider and model are required (no default is configured for detection)`,
`provider '<name>' does not offer language detection`, `model '<model>' is not allowed for detection on <provider>`, and a `top_k` outside 1 to 5
(a validation list). The models and how they behave are in [Providers and models](../providers.md#language-detection).

## GET /v1/providers

Describes this deployment: the enabled providers with the models allowed per task and their language codes, the configured defaults, and the
size limits.

```bash
curl -s $TAAS/v1/providers -H "Authorization: Bearer $TOKEN" -H "X-Tenant-Id: $TENANT"
```

```json
{
  "providers": [
    {
      "name": "bhashini",
      "tasks": {
        "translation": [
          {"model": "bhashini/bodhan/Indic-trans-v4", "languages": ["as", "bn", "doi", "en", "gom", "gu", "hi", "kn", "ks", "ml", "mni", "mr", "ne", "or", "sa", "sat", "sd", "ta", "te"]},
          {"model": "ai4bharat/indictrans-v2-all-gpu--t4", "languages": ["as", "bn", "doi", "en", "gom", "gu", "hi", "kn", "ks", "ml", "mni", "mr", "ne", "or", "sa", "sat", "sd", "ta", "te"]},
          {"model": "bhashini/iiith/nmt-all", "languages": ["as", "awa", "bho", "bn", "bra", "brx", "doi", "en", "gom", "gu", "hi", "kha", "kn", "ks", "lus", "mag", "mai", "ml", "mni", "mr", "ne", "or", "pa", "sa", "sat", "sd", "ta", "te", "tu", "ur"]}
        ],
        "transliteration": [
          {"model": "ai4bharat/indicxlit--cpu-fsv2", "languages": ["as", "bn", "brx", "doi", "en", "gom", "gu", "hi", "kn", "ks", "mai", "ml", "mni", "mr", "ne", "or", "pa", "sa", "sat", "sd", "si", "ta", "te", "ur"]}
        ],
        "detection": [
          {"model": "bhashini/indic-lang-detection-all", "languages": null},
          {"model": "bhashini/iiiith/indic-lang-detection-all", "languages": null},
          {"model": "bhashini/indic/tld", "languages": null}
        ]
      },
      "transliterate_translate": true
    }
  ],
  "defaults": {"translation": null, "transliteration": null, "detection": null},
  "limits": {"max_items_per_request": 200, "max_text_chars": 5000, "max_request_bytes": 8388608, "enable_compare": false}
}
```

This is a default deployment: no defaults are configured, so `defaults` hold `null`. When the operator sets `DEFAULT_TRANSLATION_PROVIDER` and
`DEFAULT_TRANSLATION_MODEL`, `defaults.translation` is `{"provider": "bhashini", "model": "bhashini/iiith/nmt-all"}` (or whatever was set). A provider
that does not list the languages of a model shows `"languages": null`; the detection models always do, because a detector is not tied to a language list. Providers that are not enabled are not listed.

`transliterate_translate` says whether the provider can serve [`/v1/transliterate-translate`](#post-v1transliterate-translate) (it has a model for both steps and can run them in one call). The `detection` task appears only for a provider that offers detection, and `defaults.detection` is set with `DEFAULT_DETECTION_PROVIDER` and `DEFAULT_DETECTION_MODEL`.

## POST /v1/compare

A quality check: the same items through two or more provider and model targets, side by side. **It is off unless the operator sets
`ENABLE_COMPARE=true`.** When it is off, the endpoint answers `404 {"detail": "Not found."}` to everybody, whatever they send. `GET /v1/providers`
reports `limits.enable_compare`.

| Field | Type | Required | Meaning |
|---|---|---|---|
| `task` | `translate` or `transliterate` | yes | What to run |
| `source_language`, `target_language` | string | source yes; target default `en` | As in translate |
| `items` | list | yes | At most `COMPARE_MAX_ITEMS` (default 20) |
| `targets` | list of `{"provider", "model"}` | yes | 2 to `COMPARE_MAX_TARGETS` (default 4), each pair unique |
| `trace.caller_trace_id` | string | no | Your own id |

Each target is checked like a normal request; a bad target is a `422` that names its index (`targets[1]: model 'nope' is not allowed for translation on bhashini`).
Compare never applies the glossary: the point is to see what each model says on its own.

```bash
curl -s $TAAS/v1/compare \
  -H "Authorization: Bearer $TOKEN" -H "X-Tenant-Id: $TENANT" -H "Content-Type: application/json" \
  -d '{
    "task": "translate",
    "source_language": "kn",
    "target_language": "en",
    "items": [{"id": "a2", "text": "ವ್ಯವಸಾಯ"}],
    "targets": [
      {"provider": "bhashini", "model": "bhashini/bodhan/Indic-trans-v4"},
      {"provider": "bhashini", "model": "bhashini/iiith/nmt-all"}
    ]
  }'
```

```json
{
  "request_id": "req_01MA7MX3JPE81K339GTYX8APYR",
  "task": "translate",
  "source_language": "kn",
  "target_language": "en",
  "results": [
    {
      "id": "a2",
      "outputs": [
        {"provider": "bhashini", "model": "bhashini/bodhan/Indic-trans-v4", "status": "ok", "text": "Business"},
        {"provider": "bhashini", "model": "bhashini/iiith/nmt-all", "status": "ok", "text": "Farming"}
      ]
    }
  ],
  "targets": [
    {"provider": "bhashini", "model": "bhashini/bodhan/Indic-trans-v4", "failed": 0, "ok": 1},
    {"provider": "bhashini", "model": "bhashini/iiith/nmt-all", "failed": 0, "ok": 1}
  ]
}
```

`targets` summarises each target: how many items failed and how many worked. `outputs` has one entry per target, in the order of `targets`. A failed output has an `error` instead of a `text`. A target that is down does not
fail the call: its items come back `failed` and the other targets still answer, and the answer is `200` even when every target is down.

## Glossary endpoints

The [Glossary](../glossary.md) page explains the statuses and the matching rules. All glossary endpoints work on the glossary of the tenant in
`X-Tenant-Id`; an entry of another tenant answers `404`.

An entry has these fields:

| Field | Type | Meaning |
|---|---|---|
| `id` | uuid | Assigned by the service |
| `english_term` | string | The correct English term (up to `GLOSSARY_MAX_TERM_CHARS` characters) |
| `language` | string | The code of the native language: one of the 22 Bhashini template languages (not `en`) |
| `native_term` | string | The term in that language |
| `also_ok` | list of strings | English words or phrases that are also correct (at most 20) |
| `wrong_english` | list of strings | English words the model is known to produce wrongly (at most 20). Needed for `replace` |
| `note` | string or null | Free text, up to 1000 characters |
| `status` | string | `draft`, `ready`, `sent`, `accepted` or `rejected` |
| `export_id` | uuid or null | The export that last included the entry |
| `created_at`, `updated_at`, `sent_at` | timestamp | UTC; `sent_at` is null until the entry is `sent` |

### POST /v1/glossary/entries

Creates an entry. It is always created as `draft`. Required: `english_term`, `language`, `native_term`.

```bash
curl -s $TAAS/v1/glossary/entries \
  -H "Authorization: Bearer $TOKEN" -H "X-Tenant-Id: $TENANT" -H "Content-Type: application/json" \
  -d '{"english_term": "farming", "language": "kn", "native_term": "ವ್ಯವಸಾಯ",
       "also_ok": ["agriculture"], "wrong_english": ["business"], "note": "Bhashini model says business"}'
```

Status `201`:

```json
{
  "id": "46d2369c-5ca0-405a-b7b7-afa63523c348",
  "english_term": "farming",
  "language": "kn",
  "native_term": "ವ್ಯವಸಾಯ",
  "also_ok": ["agriculture"],
  "wrong_english": ["business"],
  "note": "Bhashini model says business",
  "status": "draft",
  "export_id": null,
  "created_at": "2026-12-19T17:16:59.193527Z",
  "updated_at": "2026-12-19T17:16:59.193527Z",
  "sent_at": null
}
```

Creating the same entry again (same tenant, language, English term ignoring case, and native term) is a `409`; the message names the existing entry:

```json
{"detail": "An entry with the same english_term, language and native_term already exists (id 46d2369c-5ca0-405a-b7b7-afa63523c348)."}
```

A value that breaks a rule is a `422` with one message, for example `language must not be 'en': a native term is written in one of the other template languages`.

### GET /v1/glossary/entries

Lists entries, ordered by English term, language, native term and id.

| Query parameter | Default | Meaning |
|---|---|---|
| `status` | all | `draft`, `ready`, `sent`, `accepted` or `rejected` |
| `language` | all | A native language code |
| `q` | none | Text to find in the English or native term (case-insensitive, anywhere in the term; up to 200 characters) |
| `limit` | 50 | 1 to 200 |
| `offset` | 0 | Number of entries to skip |

```bash
curl -s "$TAAS/v1/glossary/entries?status=ready&language=kn&limit=10" \
  -H "Authorization: Bearer $TOKEN" -H "X-Tenant-Id: $TENANT"
```

```json
{
  "items": [
    {
      "id": "46d2369c-5ca0-405a-b7b7-afa63523c348",
      "english_term": "farming",
      "language": "kn",
      "native_term": "ವ್ಯವಸಾಯ",
      "also_ok": ["agriculture"],
      "wrong_english": ["business"],
      "note": "Bhashini model says business",
      "status": "ready",
      "export_id": null,
      "created_at": "2026-12-19T17:16:59.193527Z",
      "updated_at": "2026-12-19T17:16:59.237748Z",
      "sent_at": null
    }
  ],
  "total": 1,
  "limit": 10,
  "offset": 0
}
```

`total` is the number of entries that match the filters, not the size of the page.

### GET /v1/glossary/entries/{id}

```bash
curl -s $TAAS/v1/glossary/entries/46d2369c-5ca0-405a-b7b7-afa63523c348 \
  -H "Authorization: Bearer $TOKEN" -H "X-Tenant-Id: $TENANT"
```

Answers the entry (the same object as above). An unknown id, or an id of another tenant, is `404` with `{"detail": "Glossary entry not found."}`.
An id that is not a UUID is a `422`.

### PATCH /v1/glossary/entries/{id}

Changes the fields you send; the rest stay. Send at least one field (`{}` is a `422`: `nothing to change: send at least one field`).
You can send any creation field, `status`, and `note` (send `"note": null` to clear it). The term fields (`english_term`, `language`,
`native_term`, `also_ok`, `wrong_english`) can be changed only while the entry is `draft` or `rejected`; the note can always be changed.

Review an entry (draft to ready):

```bash
curl -s -X PATCH $TAAS/v1/glossary/entries/46d2369c-5ca0-405a-b7b7-afa63523c348 \
  -H "Authorization: Bearer $TOKEN" -H "X-Tenant-Id: $TENANT" -H "Content-Type: application/json" \
  -d '{"status": "ready"}'
```

The answer is the updated entry with `"status": "ready"` and a new `updated_at`. Allowed status moves: `draft` to `ready` or `rejected`, `ready` to `draft` or
`rejected`, `sent` to `accepted` or `rejected`, `rejected` to `draft`; `accepted` is final. `sent` is reached only through
[export confirmation](#post-v1glossaryexportconfirm). Refused changes are `409`:

```json
{"detail": "The terms of an entry can only be changed while it is draft or rejected (it is ready); move it back to draft first."}
```

```json
{"detail": "An entry becomes 'sent' only when its export is confirmed."}
```

### DELETE /v1/glossary/entries/{id}

Deletes a `draft` or `rejected` entry.

```bash
curl -s -X DELETE $TAAS/v1/glossary/entries/40545ac0-e484-4643-9e18-666c0cb341f6 \
  -H "Authorization: Bearer $TOKEN" -H "X-Tenant-Id: $TENANT" -w "%{http_code}\n"
```

```text
204
```

Status `204` has no body. An entry in another status is `409`:

```json
{"detail": "Only a draft or rejected entry can be deleted (it is ready)."}
```

### GET /v1/glossary/export

Exports entries in the Bhashini glossary template: one sheet (`Sheet1`) with 23 header cells (`en | English`, then the 22 languages) and one row per
English term. Several native terms of one language for one English term give extra rows that repeat the English term.

| Query parameter | Default | Meaning |
|---|---|---|
| `format` | `xlsx` | `xlsx`, `csv` or `json` |
| `status` | `ready` | `draft`, `ready`, `sent`, `accepted` or `all` (all except `rejected`) |

The response carries the **export id** in the `X-Export-Id` header (and in the body of the json form), `Cache-Control: no-store`, and for xlsx and csv a
`Content-Disposition` with a file name such as `bhashini-glossary-20261219.xlsx`. The entries keep their status; they become `sent` only when you
confirm the export.

Download the spreadsheet and read the export id from the headers:

```bash
curl -s "$TAAS/v1/glossary/export?format=xlsx&status=ready" \
  -H "Authorization: Bearer $TOKEN" -H "X-Tenant-Id: $TENANT" \
  -D headers.txt -o bhashini-glossary.xlsx
grep -i x-export-id headers.txt
```

```text
x-export-id: edc2109d-edc1-5365-8516-72ac638551c3
```

The csv form is UTF-8 with a byte-order mark and CRLF line breaks; its first lines are the header row and then one line per row:

```bash
curl -s "$TAAS/v1/glossary/export?format=csv" \
  -H "Authorization: Bearer $TOKEN" -H "X-Tenant-Id: $TENANT" -o bhashini-glossary.csv
```

```text
en | English,as | Assamese,bn | Bengali,brx | Bodo,doi | Dogri,gom | Konkani,gu | Gujarati,hi | Hindi,kn | Kannada,ks | Kashmiri,mai | Maithili,ml | Malayalam,mni | Manipuri,mr | Marathi,ne | Nepali,or | Odia,pa | Punjabi,sa | Sanskrit,sat | Santali,sd | Sindhi,ta | Tamil,te | Telugu,ur | Urdu
farming,,,,,,,,ವ್ಯವಸಾಯ,,,,,,,,,,,,,,
```

The json form returns the same table as data:

```bash
curl -s "$TAAS/v1/glossary/export?format=json&status=ready" \
  -H "Authorization: Bearer $TOKEN" -H "X-Tenant-Id: $TENANT"
```

```json
{
  "export_id": "edc2109d-edc1-5365-8516-72ac638551c3",
  "count": 1,
  "columns": ["en | English", "as | Assamese", "bn | Bengali", "brx | Bodo", "doi | Dogri", "gom | Konkani", "gu | Gujarati", "hi | Hindi", "kn | Kannada", "ks | Kashmiri", "mai | Maithili", "ml | Malayalam", "mni | Manipuri", "mr | Marathi", "ne | Nepali", "or | Odia", "pa | Punjabi", "sa | Sanskrit", "sat | Santali", "sd | Sindhi", "ta | Tamil", "te | Telugu", "ur | Urdu"],
  "rows": [
    ["farming", "", "", "", "", "", "", "", "ವ್ಯವಸಾಯ", "", "", "", "", "", "", "", "", "", "", "", "", "", ""]
  ]
}
```

The export id is derived from the content: exporting unchanged entries again gives the same id; any edit gives a new one. See
[Glossary](../glossary.md#export-and-confirm). An export that would have more rows than `GLOSSARY_EXPORT_MAX_ROWS` is a `422` asking for a narrower
status filter; `status=rejected` is a `422` too.

### POST /v1/glossary/export/confirm

Tells the service that you sent the exported file to the Bhashini team. The `ready` entries that carry the export id become `sent`.

```bash
curl -s $TAAS/v1/glossary/export/confirm \
  -H "Authorization: Bearer $TOKEN" -H "X-Tenant-Id: $TENANT" -H "Content-Type: application/json" \
  -d '{"export_id": "edc2109d-edc1-5365-8516-72ac638551c3"}'
```

```json
{"export_id": "edc2109d-edc1-5365-8516-72ac638551c3", "confirmed": 1}
```

`confirmed` is the number of entries moved. Confirming the same export again is still `200`, with `confirmed` `0`. An export id that no entry of your tenant
carries (unknown, or replaced because an entry changed after the export) is `404`:

```json
{"detail": "Export not found."}
```

## GET /v1/requests/{request_id}

Returns the record of one of your own earlier calls: what was asked and how it ended, never the text.

```bash
curl -s $TAAS/v1/requests/req_01MA7MX35VPEHX08VR3TT67EDA \
  -H "Authorization: Bearer $TOKEN" -H "X-Tenant-Id: $TENANT"
```

```json
{
  "request_id": "req_01MA7MX35VPEHX08VR3TT67EDA",
  "caller_trace_id": null,
  "tenant_id": "demo",
  "service_id": "7764a21e-7b75-4669-94d5-429de12e8cba",
  "endpoint": "POST /v1/translate",
  "provider": "bhashini",
  "model": "bhashini/bodhan/Indic-trans-v4",
  "source_language": "hi",
  "target_language": "en",
  "items": 1,
  "chars": 18,
  "failed_items": 0,
  "http_status": 200,
  "error_kind": null,
  "latency_ms": 2,
  "created_at": "2026-12-19T17:16:59.454131Z"
}
```

- `caller_trace_id` holds your own id when you sent one.
- A record exists for every call that got past authentication, including a `429` for an authenticated service and a `422` or `404` of an authenticated call. A call refused
  earlier (`400`, `401`, `403`, `413`, or the shared unauthenticated `429`) has no record; it is in the logs only.
- The record is written right after the response is sent, so a read in the same millisecond can miss it.
- An unknown id, an id of another tenant, and a string that cannot be an id (more than 64 characters, or anything but letters, digits, `_` and `-`) are the same `404`: `{"detail": "Request not found."}`.
- Records are kept for `REQUEST_LOG_RETENTION_DAYS` (default 90) and are written only when `REQUEST_LOG_DB` is `true`.

## GET /health

No authentication. Answers `200` while the process is running.

```bash
curl -s $TAAS/health
```

```json
{"status": "ok", "version": "0.1.0"}
```

## GET /ready

No authentication. Answers `200` when the database answers (within 3 seconds, and the tables exist) and at least one provider is configured.

```bash
curl -s $TAAS/ready
```

```json
{"status": "ready", "checks": {"database": "ok", "providers": ["bhashini"]}}
```

When a check fails the status is `503` and the failed check says only `unavailable` (the reason is in the service's log):

```json
{"status": "not_ready", "checks": {"database": "unavailable", "providers": ["bhashini"]}}
```

`/ready` does not turn `503` when Bhashini itself is down, so an outage at a provider does not take the instance out of rotation. Point a load
balancer's readiness probe at `/ready` and its liveness probe at `/health`.
