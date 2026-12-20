# How it works

This page explains the ideas you need before you read the [API guide](api/index.md). It is about behaviour, not about every field.

## Tenants and calling services

Two things identify a call:

- A **calling service** is a system that calls TaaS, for example a data-analysis service. It has one secret token (`svc_...`), sent as
  `Authorization: Bearer <token>`.
- A **tenant** is the programme or data owner the call is made for. It is sent as `X-Tenant-Id: <tenant-id>`.

A calling service may act for several tenants, but only for the ones it has been **granted**. The glossary and the request records belong to
a tenant: tenant `a` never sees the glossary of tenant `b`, and a resource of another tenant answers `404`, not `403`, so its existence is not
revealed.

Tenants, services, grants and tokens are managed by an operator with database access (`scripts/add_service.py`, see the
[runbook](runbook.md#tenants-calling-services-and-tokens)). There is deliberately no API for it. Only a SHA-256 hash of a token is stored.

## Tasks: translate and transliterate

| Task | Endpoint | What it does | Example |
|---|---|---|---|
| Translate | `POST /v1/translate` | Renders the meaning in another language | Kannada `ವ್ಯವಸಾಯ` becomes `farming` |
| Transliterate | `POST /v1/transliterate` | Renders the sound in another script, keeping the word | `namaste` becomes `ನಮಸ್ತೆ`; `ಮೈಸೂರು` becomes `Mysuru` |

Both take a `source_language` and a `target_language` (default `en`) as language codes such as `kn`, `hi`, `mr`, `en`.

## Providers and models are chosen per request

A **provider** is the company behind a call (`bhashini`, or `google` when enabled). A **model** is one of the provider's engines. Each
request names both:

```json
{"provider": "bhashini", "model": "bhashini/bodhan/Indic-trans-v4", "source_language": "kn", "items": [...]}
```

`provider` and `model` come together or not at all. If you leave both out, the deployment's default for that task is used; if the operator
has not configured a default, the request is refused with `422`. A deployment only accepts the providers and models its operator has allowed,
and each model supports only some languages and pairs. `GET /v1/providers` lists what is on offer. See [Providers and models](providers.md).

TaaS never switches providers on its own. Two models can translate the same word differently, and a silent change would go unnoticed, so the
caller decides.

## Items, ids and results

A request carries a list of **items**. Each item has an `id` that you choose (unique within the request) and a `text`. The answer has one result
per item, in the same order, and each result carries the same `id`, so you can match results to inputs. A convenient id is `<submission id>:<question number>`.

A result has a `status`:

| Status | Meaning |
|---|---|
| `ok` | The `text` is the provider's output (or the glossary-corrected output) |
| `needs_review` | Only with the glossary on. The text was translated, but a glossary entry that applies to the source text could not confirm the output: it contains a known wrong word and you asked only to `flag` it, or it contains neither the correct term nor a known wrong word. The text is returned unchanged |
| `failed` | No output. The result has an `error` with a `kind` and a `message` and no `text` |

## Partial results

A request is answered with `200` even when some items fail. Problems with one text are reported on that item:

| `error.kind` | Meaning | Retry? |
|---|---|---|
| `bad_request` | The text is not accepted, for example it is longer than `MAX_TEXT_CHARS`, or the provider refused it | No |
| `service` | The provider failed after its retries (server error, timeout, network, an unusable answer) | Yes, later |
| `quota` | The provider's rate limit or quota | Yes, later |
| `auth` | The provider rejected TaaS's credentials | No: the operator must fix them |

Only a failure of the whole call is an HTTP error: when every call to the provider failed for a reason that is not about a text (an outage,
rejected credentials, the request deadline), the answer is `502` (or `503` for an exhausted quota) instead of 200 with every item failed. Provider
calls are retried with a growing wait before TaaS gives up, and a batch that the provider rejects is sent again text by text so one bad text
does not hide the others. The whole request must finish within `REQUEST_TIMEOUT_SECONDS`; items still running at that moment fail with
`service` and the message `request timeout`.

The `usage` block of the answer counts `items`, `chars` and `failed`, so you can see at a glance whether a batch was clean.

## The glossary

A provider can translate a word consistently wrongly. The glossary records such corrections: an English term, the native term in one of 22 template
languages, words that are acceptable (`also_ok`) and words that are known to be wrong (`wrong_english`). Entries start as `draft`, a person
reviews them and sets them to `ready`, and only reviewed entries act on translations.

With `options.glossary` on a translation into English you choose what happens when the output contains a known wrong word:

- `off` (default): nothing; the output is returned as the provider gave it.
- `flag`: the text is left alone and the item gets `needs_review`.
- `replace`: the wrong word is replaced by the correct English term and the item gets `corrected: true`. (If the output contains neither the correct term nor a known wrong word, there is nothing to replace and the item is flagged, as with `flag`.)

The same entries can be exported in the Bhashini glossary template (xlsx, csv or json) to send to the Bhashini team, who can then fix the model. After
you have sent the file, you confirm the export and the entries become `sent`. The statuses, the matching rules and the limits are on the
[Glossary](glossary.md) page.

## Request ids and traces

Every response, errors included, carries an `X-Request-ID` header such as `req_01MA7MX34TD5BWMDF3B6D9PNPT`. TaaS generates it, and the same id is in the `request_id`
field of a translate, transliterate or compare answer and on every log line of that request.

To follow one call across systems, send your own id as an `X-Request-ID` request header (1 to 200 printable ASCII characters) or as
`trace.caller_trace_id` in the body. TaaS stores it as `caller_trace_id` and puts it on the log lines; it never replaces TaaS's own id in
the response. If both are sent, the body value wins. A header value that is not valid is ignored without an error. A `traceparent` header is logged as a field too.

`GET /v1/requests/{request_id}` returns the record of one of your own calls: endpoint, provider, model, languages, item and character counts,
failed items, status, latency. It never contains text.

## What is stored

| Where | What | What is never there |
|---|---|---|
| Database | tenants, calling services (token hash only), grants, glossary entries, one metadata record per authenticated call | request or response texts, tokens |
| Logs | one summary line per request (endpoint, status, latency, counts, provider, model, ids), plus warnings and errors | request or response texts, tokens, the `Authorization` header, provider error bodies |

Glossary entries are the only user text TaaS keeps: the words you chose to record. A developer can switch on text logging with `LOG_PAYLOADS=true`
for debugging with invented data; the service refuses that setting when `ENV=prod`. Request records older than `REQUEST_LOG_RETENTION_DAYS`
can be deleted with `translation-service purge-request-log`.

## Limits and protection

- Size limits: `MAX_ITEMS_PER_REQUEST` items per request, `MAX_TEXT_CHARS` characters per text and `MAX_REQUEST_BYTES` per request body.
- Optional rate limit per calling service: `RATE_LIMIT_PER_MINUTE`.
- A timeout for the whole request and a cap on concurrent provider calls.

The values are in [Configuration](configuration.md), and `GET /v1/providers` reports the size limits that are active.
