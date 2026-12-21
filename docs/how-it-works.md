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

## Tasks: translate, transliterate, and the two combined ones

| Task | Endpoint | What it does | Example |
|---|---|---|---|
| Translate | `POST /v1/translate` | Renders the meaning in another language | Kannada `ವ್ಯವಸಾಯ` becomes `farming` |
| Transliterate | `POST /v1/transliterate` | Renders the sound in another script, keeping the word | `namaste` becomes `ನಮಸ್ತೆ`; `ಮೈಸೂರು` becomes `Mysuru` |

Both take a `source_language` and a `target_language` (default `en`) as language codes such as `kn`, `hi`, `mr`, `en`.

Two more endpoints build on these:

| Endpoint | What it does | Example |
|---|---|---|
| `POST /v1/transliterate-translate` | Spells Romanized text in its own script, then translates it, in one provider call | `nanage shikshaka aagabeku` becomes `ನನಗೆ ಶಿಕ್ಷಕ ಆಗಬೇಕು`, then `I want to be a teacher.` |
| `POST /v1/detect-language` | Guesses the language of each text | a text becomes `kn`, script `Knda`, confidence `0.9978` |

They are described in [Romanized text in one call](#romanized-text-in-one-call) and [Language detection](#language-detection) below.

## Romanized text in one call

People often type their own language in Latin letters: `nanage shikshaka aagabeku` is Kannada. A translation model does not read that well. It
reads the language's own script, so the text has to be spelled in `ನನಗೆ ಶಿಕ್ಷಕ ಆಗಬೇಕು` first. `POST /v1/transliterate-translate` does both steps for you:

1. **Transliterate.** The Latin letters are written in the script of `source_language` (`kn`), with the `transliteration_model`. The source is
   always the language of the text, never `en`: TaaS asks the provider to go from English letters to that language's script.
2. **Translate.** The spelled text is translated into `target_language` (English by default) with the `model`.

With Bhashini both steps are **one pipeline call with two tasks**. Bhashini gives several spelling candidates for a word, and the translation
step reads the **first** one; the first candidate is also what you get back as `transliterated_text`. TaaS sends the batch once, not twice, and the
second step never leaves Bhashini. If the provider fails for a text, the item is `failed`, exactly as in `/v1/translate`.

It is a separate endpoint on purpose. Only a provider that can do both steps may serve it, so a request that names Google is refused with
`422`: Google has no transliteration, and doing the two steps on two providers would hide a quality difference from you. `GET /v1/providers`
shows `transliterate_translate: true` for the providers that qualify.

**Where the glossary is applied.** The glossary entries are written in the language's own script, not in Latin letters. With `options.glossary`
on, TaaS therefore matches an entry against the **native-script spelling** (`transliterated_text`), then checks the English output as usual.
The `text` you get back is the English output with the glossary's flag or fix, and `transliterated_text` is left as it was.

## Language detection

`POST /v1/detect-language` asks a provider which language each text is in. It is a different kind of call: nothing is translated, there is no
`source_language`, and the answer is a list of guesses.

!!! warning "A guess, not a fact"
    Detection models disagree with each other, and wrong answers can come with a high confidence. Never act on one answer alone: a low confidence
    is a reason to check, a high one is not proof, the script is the most dependable part, and the language inside Latin script is the weakest. See
    [Providers and models](providers.md#language-detection) for what we saw and how to use the answer.

TaaS **normalises** what the provider returns, so you get the same shape from every model:

| Part | What TaaS does |
|---|---|
| Guesses | At most `top_k` (1 to 5, default 1) per text, **best first**: sorted by confidence, and equal scores keep the provider's order. `top_k` is an upper limit: the models usually give one guess per text, so you often get one |
| Language code | The provider's own code, in lower case. Google's `mni-Mtei` is returned as `mni`. A code is not checked against the translation tables: a detector may name a language no translation model speaks |
| Confidence | A number from 0 to 1. A score a hair above 1 (such as 1.00005) is clamped to 1.0. The model `bhashini/indic/tld` mixes scales (0.9997 for one text, a literal 100.0 for another), so for that model a number above 1 is read as a percentage and divided by 100; for the other models a number clearly above 1 drops the guess, as does a score that is not a number. The scales are comparable in range, not in meaning, and a high score is not proof: see the warning above |
| Script | An ISO 15924 code such as `Latn` or `Knda`. The provider's value when it gives one; otherwise TaaS reads it from the letters of the text with a local table (no provider call). `script` is left out when the text has no letter of a known script |

A guess without a usable code or score is dropped. If nothing is left for a text, that item is `failed` with `kind: "service"` and the message
`provider returned no language for this text`, and the other items are still answered. The glossary does not apply to detection.

## Providers and models are chosen per request

A **provider** is the company behind a call (`bhashini`, or `google` when enabled). A **model** is one of the provider's engines. Each
request names both:

```json
{"provider": "bhashini", "model": "bhashini/bodhan/Indic-trans-v4", "source_language": "kn", "items": [...]}
```

`provider` and `model` come together or not at all (`/v1/transliterate-translate` also needs `transliteration_model`). If you leave them out, the deployment's default for that task is used; if the operator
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
