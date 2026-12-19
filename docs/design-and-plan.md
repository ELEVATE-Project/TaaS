<!-- Copied from the analytics-service repository (docs/translation-service-plan.md) when this repository was created. This copy is the design record; the code and README here are the source of truth for what is built. -->

# Translation as a Service (TaaS): design and implementation plan

Status: the server is built (2026-12-16) in `translation-service/` and reviewed; analytics-service has not been switched to it yet (section 11). Written 2026-12-15, updated 2026-12-16 with the owner's answers (section 2). Where the code differs from this text, the code and its README win; the differences are listed in section 16. Katha story 2160 (Analytics Dashboard).
Audience: engineers who will build and review the service.
Inputs: the story, the in-process step we already have (`docs/feedback-translation-plan.md`, `app/services/translation/`), the model
comparison on real answers, and the AI-Service repo (https://github.com/ELEVATE-Project/AI-Service) for the auth model.

## 1. What we are building

A small, separate HTTP service that translates and transliterates text. It is not tied to Google Forms or to analytics-service.
analytics-service becomes its first caller, through a thin client, instead of calling Bhashini itself.

| Story point | Where in this plan |
|---|---|
| Separate reusable service with an API | sections 3, 4 |
| Bhashini and Google Translate behind one interface | section 5 |
| Provider and model chosen by configuration, never in code | sections 4.2, 7 |
| Run two providers side by side to compare | section 4.5 |
| Bhashini glossary: store, API, export in the template format | section 6 |
| Failure behaviour (retries, partial results, one provider down) | section 4.6 |
| Security and privacy (no respondent text in logs, secrets in config, access control) | sections 7, 9, 10 |
| Migration of analytics-service | section 11 |
| Hosting, deployment, monitoring, cost, tests | sections 12, 13 |

Your six additions (all covered): 1. provider and model switch in the request body (4.2). 2. environment variables (7). 3. minimal
database (8). 4. logging (9). 5. traceability (10). 6. tenant auth like AI-Service (4.1).

## 2. Decisions and the owner's answers

Decisions (change them in review if you disagree):

| # | Decision | Why |
|---|---|---|
| D1 | Stack: Python 3.10+, FastAPI, pydantic-settings, structlog, SQLAlchemy 2 async with asyncpg, Alembic, Postgres | Same as AI-Service and close to analytics-service, so the team already knows it |
| D2 | The service is stateless for text: request text is never stored. It stores only tenants, service tokens, glossary entries and request metadata | Privacy and "minimal DB" |
| D3 | Raw translate and transliterate endpoints first. The smart per-cell logic of our Google Forms step (option dictionary, state and district columns, retry bookkeeping) stays in analytics-service | That logic is about Google Forms, not about language. Our client protocol (`translate`, `transliterate`) is already the seam |
| D4 | Provider and model are chosen per request, per task (translation and transliteration separately), validated against an allow-list from the environment | You asked for it, and Google may not offer standalone transliteration, so the two tasks must be switchable independently |
| D5 | Synchronous batch API with caps. No job queue in v1 | analytics-service already calls it one submission at a time and batches inside the call. A queue can come later |
| D6 | Service-level credentials (one Bhashini token, one Google account) in v1. No per-tenant provider keys | AI-Service has per-tenant keys; we do not need them yet |
| D7 | Glossary entries are tenant-scoped. Exports are per tenant | Simple and safe; a global export is an admin action in a later phase |
| D8 | The service has a repository of its own. It is developed in a new directory of this working tree that is its own git repository, so it can be pushed to its remote at any time | Section 12 |

| D9 | The service acts on glossary entries in the output: modes `off`, `flag` and `replace` (6.4). `replace` is targeted: it only changes a known wrong rendering that we recorded for an entry | Answer to Q2 |
| D10 | Google Translate is a first-class provider from the start, and respondent text may be sent to it | Answer to Q3 |

Answers given on 2026-12-16 to the questions of the first version of this plan:

| # | Question | Answer | Effect on the plan |
|---|---|---|---|
| Q1 | Follow AI-Service auth exactly (Bearer service token plus `X-Tenant-Id`) instead of HTTP Basic? | Yes, exactly as AI-Service | Section 4.1 stands as written |
| Q2 | Should TaaS act on our glossary entries while Bhashini catches up? | Yes | Section 6.4: `flag` and `replace` modes; entries get a `wrong_english` field so a replacement is targeted |
| Q3 | May respondent text be sent to Google? | Yes, Google is included and sending the text is approved | Section 5.3: no approval gate. Tests still use small samples only, never bulk. Google Cloud credentials are now a prerequisite (section 13, phase 0) |
| Q4 | What if one English term has two native spellings? | Not decided here: ask the Bhashini team | Moved to the list of questions for the Bhashini team (section 15). Until they answer, the export writes each extra spelling as an extra row with the same English term |
| Q5 | One repository for the server, a small client in analytics-service? | Answered together with a question about how to build and push: build in a new directory, with its own git repository inside it | Section 12 rewritten |

## 3. Architecture

```
  analytics-service  --HTTPS-->  TaaS (FastAPI)  --+--> Bhashini (Dhruva pipeline)
  other callers                    |               +--> Google Cloud Translation v3
                                   +--> Postgres (tenants, tokens, glossary, request log)
```

Folders of the new project (`translation-service/`, a `src` layout like AI-Service):

```
translation-service/
  pyproject.toml  alembic.ini  .env.example  Dockerfile  docker-compose.yml  README.md
  src/translation_service/
    main.py                  # create_app(), routers, middleware
    config.py                # Settings (pydantic-settings), fail-fast validation
    auth.py                  # bearer token -> calling service -> tenant
    api/        translate.py  transliterate.py  compare.py  glossary.py  health.py  schemas.py  errors.py
    providers/  base.py  registry.py  bhashini.py  google.py  languages.py
    glossary/   service.py  export.py          # xlsx / csv / json in the Bhashini template shape
    db/         session.py  models.py  migrations/versions/
    log.py  tracing.py  limits.py  request_log.py  core.py  cli.py
  scripts/      add_service.py  seed_glossary.py
  tests/
```

Nothing under it imports from `app/` (analytics-service). The existing `app/services/translation/bhashini.py` is copied in as the
starting point of the Bhashini provider, not moved.

## 4. API

Base path `/v1`. JSON in and out. Every endpoint except `/health` needs the headers in 4.1.

### 4.1 Authentication and tenants (like AI-Service)

- `Authorization: Bearer svc_<token>` names the calling service. `X-Tenant-Id: <tenant slug>` names the tenant it acts for.
- The token is shown once when it is created and only its SHA-256 hash is stored (`calling_services.bearer_token_hash`).
- A service may act only for the tenants granted to it (`calling_service_tenants`). Tokens and tenants are created with
  `scripts/add_service.py`, not through the API.
- Errors (same wording as AI-Service so clients behave the same):

| Case | Status | Detail |
|---|---|---|
| No or malformed Authorization header | 401 | `Missing or malformed Authorization header.` |
| Token not found or the service is inactive | 401 | `Invalid bearer token.` |
| No `X-Tenant-Id` | 400 | `Missing X-Tenant-Id header.` |
| Tenant unknown, inactive or not granted to this service | 403 | `Service is not authorised to act on behalf of tenant '<id>'.` |

- Token lookup compares hashes in constant time. A token is never logged.

### 4.2 Translate: `POST /v1/translate`

The provider and the model are in the body (decision D4):

```json
{
  "provider": "bhashini",
  "model": "bhashini/bodhan/Indic-trans-v4",
  "source_language": "kn",
  "target_language": "en",
  "items": [
    {"id": "sub-123:4", "text": "..."},
    {"id": "sub-123:6", "text": "..."}
  ],
  "options": {"glossary": "replace"},
  "trace": {"caller_trace_id": "abc-123"}
}
```

- `provider` and `model` are required, unless the service has a default configured for the task (section 7). Both are checked against the
  allow-list. An unknown or disabled provider or model is a 422 that names the field.
- `source_language` is a code (`kn`, `hi`, `mr`, `te`, `or`, ...). `target_language` defaults to `en`.
  Language codes are mapped per provider in `providers/languages.py` (for example Odia, Konkani, Manipuri differ between providers).
- `items[].id` is chosen by the caller and echoed back, so the caller can map results without relying on order.
- `options.glossary`: `off` (default), `flag` or `replace` (section 6.4).

Response (200, even when some items fail; see 4.6):

```json
{
  "request_id": "req_01J...",
  "provider": "bhashini",
  "model": "bhashini/bodhan/Indic-trans-v4",
  "results": [
    {"id": "sub-123:4", "status": "ok", "text": "..."},
    {"id": "sub-123:6", "status": "failed", "error": {"kind": "bad_request", "message": "..."}}
  ],
  "usage": {"items": 2, "chars": 120, "failed": 1},
  "glossary": {"version": "2026-12-15T10:00:00Z", "hits": 0}
}
```

### 4.3 Transliterate: `POST /v1/transliterate`

Same shape. `source_language` and `target_language` name the scripts or languages (for example `en` to `kn` for Romanized input, `kn` to
`en` for a place name). The provider and model are chosen independently of the translate call, because the two tasks may use different
providers (section 5.3).

### 4.4 Reference endpoints

- `GET /health`: process is up (no auth). `GET /ready`: database reachable and at least one provider configured (no auth).
- `GET /v1/providers`: the providers and models this deployment allows, the tasks each supports, the language codes, the limits.
  A caller can read this instead of hard-coding model names.

### 4.5 Compare: `POST /v1/compare` (QA and evaluation only)

Takes one `items` list and a list of `{provider, model}` targets, and returns every provider's output next to each other. It is for
quality checks on real answers (the comparison we did by hand earlier). Off unless `ENABLE_COMPARE=true`, limited to small batches,
and the result is logged by counts only, like every other call.

### 4.6 Errors, partial results, limits

- Whole-request problems return an HTTP error: 400 and 422 for bad input, 401 and 403 for auth, 413 for a too large body, 429 for our
  own rate limit, 502 when a provider fails for the whole call after its retries, 503 when no provider is available.
- Item-level problems return 200 with `status: "failed"` for that item and an `error.kind`: `bad_request` (text too long, unsupported
  pair), `service` (provider error after retries), `auth` (provider rejected our credentials), `quota` (provider rate or quota).
  The same kinds our step uses today, so analytics-service keeps its retry rules.
- A failed batch from a provider is retried one text at a time, so one bad text does not hide the others (what the engine does today).
- Retries inside the provider adapter: 5xx, 408, 429 and network errors with exponential backoff (`BHASHINI_MAX_RETRIES` and `GOOGLE_MAX_RETRIES`). 4xx other
  than 408 and 429 is never retried.
- One provider down: the call returns `502` or per-item `service` errors for that provider. There is no silent switch to another
  provider, because a quality difference between providers would then go unnoticed. The caller decides (it can send the same request
  with another provider).
- Limits (all from the environment, section 7): items per request, characters per text (Bhashini: 5,000), body size, concurrent
  provider calls.

## 5. Providers

### 5.1 One interface

```python
class Provider(Protocol):
    name: str
    async def translate(self, texts, source, target, model, *, glossary=None) -> list[str]: ...
    async def transliterate(self, texts, source, target, model) -> list[str]: ...
    def supports(self, task, source, target, model) -> bool: ...
```

A registry maps `provider` to an instance, built at startup from the settings. A provider is enabled only when its credentials are
present; a provider listed in `ALLOWED_PROVIDERS` without credentials stops the service at startup.

### 5.2 Bhashini

- Port of `app/services/translation/bhashini.py`: Dhruva pipeline endpoint, `Authorization` header holding the raw token, batches of
  `BHASHINI_MAX_BATCH_SIZE` texts, retries, no redirects, https only, response size cap, errors that never carry text or the body.
- Models: the service ids sent by the caller (`bhashini/bodhan/Indic-trans-v4`, `ai4bharat/indictrans-v2-all-gpu--t4`,
  `bhashini/iiith/nmt-all`, `ai4bharat/indicxlit--cpu-fsv2`), accepted only when they are in the allow-lists `BHASHINI_TRANSLATION_MODELS` and `BHASHINI_TRANSLITERATION_MODELS`.
- Facts from the model comparison on real answers: `Indic-trans-v4` was the best on real answers but mistranslates the Kannada word for farming as
  business; the other two translated it correctly but made more mistakes overall. Which model each caller uses is therefore a request
  parameter, not a service setting.

### 5.3 Google Translate

- Cloud Translation, Advanced edition (v3) through the official async client, with a service account. Project, location and
  credentials come from the environment.
- Translation: `translateText` with `model` (a model path such as `general/nmt`; the model names to allow are confirmed in spike S1).
- Transliteration is the open point. In v3 the `transliteration_config.enable_transliteration` flag only lets Romanized source text be
  translated; it is not a call that turns Kannada script into Latin letters. I found no standalone transliteration endpoint in the
  Cloud Translation API. Spike S1 settles it. The plan does not depend on the answer, because the translation and transliteration
  providers are chosen separately: if Google cannot transliterate, a request can ask for Google translation and Bhashini
  (IndicXlit) transliteration.
- Glossary: v3 supports glossaries (`glossary_config` on `translateText`), but they are resources created from a file in Cloud Storage. They are a
  later option (section 6.5), not v1.
- Language codes are mapped (for example Manipuri and Konkani); a pair Google does not support returns `bad_request` per item.
- Sending respondent text to Google is approved (decision D10, 2026-12-16). The same rules as for Bhashini apply: the service logs no text, tests use small samples only, and a deployment can switch Google off by leaving it out of `ALLOWED_PROVIDERS`.
- Google needs a Google Cloud project with the Cloud Translation API enabled, billing, and a service account key. Somebody has to provide these before phase 3 can be tested for real (section 13).

### 5.4 Adding a provider later

One file in `providers/`, one entry in the registry, one settings block, tests with a fake transport. No change to the API.

## 6. Glossary for Bhashini

### 6.1 What it is for

Bhashini translates some words wrongly (ವ್ಯವಸಾಯ, "farming", comes back as "business" in 4 of 5 cells of the Youth (Kannada) sheet). We cannot
fix their model, so we keep a list of corrections and send it to the Bhashini team in their template format.

### 6.2 Storage

One table, `glossary_entries` (section 8). One row is one fact: an English term, a language, the term in that language. Only terms
are stored, never respondent answers; the API rejects an entry longer than `GLOSSARY_MAX_TERM_CHARS` (default 100) so a pasted answer
cannot get in.

An entry has, besides the three facts above, two optional lists that make `replace` mode safe (6.4):
- `also_ok`: other English words that are a correct rendering (for "farming": "agriculture", "cultivation");
- `wrong_english`: the English words the provider is known to produce wrongly for this term (for "farming": "business").
Both are English words only. The Bhashini export ignores them.

Status: `draft` (just added), `ready` (reviewed by a person, to be sent), `sent` (exported to Bhashini), `accepted` (Bhashini
confirmed), `rejected`. Only `ready`, `sent` and `accepted` entries are used on our side; `draft` and `rejected` never are.

### 6.3 API

| Endpoint | Purpose |
|---|---|
| `POST /v1/glossary/entries` | Add an entry: `{english_term, language, native_term, also_ok, wrong_english, note}`. Validates the language code against the template list, trims, rejects empty and duplicate entries (409 with the existing id). |
| `GET /v1/glossary/entries?status=&language=&q=` | List, with paging |
| `PATCH /v1/glossary/entries/{id}` | Change term, note or status (allowed transitions only, for example `draft` to `ready`) |
| `DELETE /v1/glossary/entries/{id}` | Remove an entry that is still `draft` or `rejected` |
| `GET /v1/glossary/export?format=xlsx\|csv\|json&status=ready` | The export, as the API response (6.3.1) |
| `POST /v1/glossary/export/confirm` | Marks the entries of a given export as `sent`. A separate call so that a download that failed does not mark anything |

6.3.1 Export format: the sheet `BHASHINI - GLOSSARY DATA TEMPLATE`:
- one sheet (`Sheet1`); row 1 has `code | Language` for the 23 languages in the template's order: `en | English`, `as | Assamese`,
  `bn | Bengali`, `brx | Bodo`, `doi | Dogri`, `gom | Konkani`, `gu | Gujarati`, `hi | Hindi`, `kn | Kannada`, `ks | Kashmiri`,
  `mai | Maithili`, `ml | Malayalam`, `mni | Manipuri`, `mr | Marathi`, `ne | Nepali`, `or | Odia`, `pa | Punjabi`, `sa | Sanskrit`,
  `sat | Santali`, `sd | Sindhi`, `ta | Tamil`, `te | Telugu`, `ur | Urdu`;
- each following row is one English term and its equivalent in each language column; empty where we have none;
- the header text is written exactly as in the template, with a test that compares it to the template's header row;
- `xlsx` is built with `openpyxl`; `csv` and `json` carry the same rows;
- the response carries an `export_id` (in a header and in the JSON form) which `confirm` takes.

First entry, added by `scripts/seed_glossary.py`: English `farming`, `kn`, `ವ್ಯವಸಾಯ`, `also_ok` = agriculture and cultivation, `wrong_english` = business, status `ready`.

### 6.4 Acting on entries in the output (decision D9)

Selected per request with `options.glossary`: `off` (default), `flag`, `replace`. It applies to `translate` only, after the provider has answered, and only to
entries of the calling tenant with status `ready`, `sent` or `accepted` whose `language` is the request's source language.

Rules, applied to each item in this order:
1. **Does the entry apply?** The source text contains the entry's `native_term`. Both are Unicode-normalised (NFC) with the invisible
   joiners U+200C and U+200D removed. The term must start at a word boundary and may be followed by more letters or marks, because
   Indic words take suffixes (the farming word with an object ending still counts).
2. **Is the output already right?** If the output contains `english_term` or any `also_ok` word as a whole word (case ignored), nothing
   is done. This also covers a text that says both "agriculture" and "business" on purpose.
3. **Is the output wrong in the known way?** If the output contains a `wrong_english` word as a whole word:
   - `replace`: that word is replaced by `english_term`, keeping a leading capital letter. At most as many replacements are made as there
     are matches of the native term in the source, so a "business" that the text really says is left alone when the farming word is
     only there once. The item comes back `status: "ok"` with `corrected: true`.
   - `flag`: the output is left as it is and the item comes back `status: "needs_review"`.
4. **Neither right nor known wrong.** The item is returned unchanged with `status: "needs_review"` (in `flag` and in `replace`), because
   the translation may have lost the term and we do not know how to repair it.
5. An entry with no `wrong_english` can only flag, also in `replace` mode.
6. Several entries can match one item; the longest native term goes first.

Every item that was touched carries `glossary: [{"entry_id", "term", "action": "replaced" | "flagged", "from", "to"}]` and the response carries
`glossary.version` (the latest update time of the entries in use), so a stored result can be traced to the entries that shaped it. No
source or output text is logged (section 9). Entries are read from the database and cached for `GLOSSARY_CACHE_SECONDS`.

Why it is targeted: replacing words blindly in a translation can make a sentence worse. Here a word is only replaced when a person
recorded that exact wrong rendering for that exact term, and the output is left alone whenever it already says something acceptable.
Tests use the real cases found so far: four cells where the provider returned "business" for the farming word (one-word answers and
a sentence), and the cell where it correctly returned "Agriculture and business".

Boundary of this feature: it corrects what we have recorded. It does not find new mistakes; the comparison endpoint and reviewers do.
Bhashini adding the entries to their glossary is still the real fix; when they have, the entry moves to `accepted` and stays harmless.

### 6.5 Later

Create a Google glossary resource from the same entries so Google translations use them natively (needs a Cloud Storage bucket and a sync step). Until then Google output is covered by the same `flag` and `replace` rules above.

## 7. Configuration (environment variables)

All settings are read once at startup (`pydantic-settings`), validated, and the service stops with a message naming the variable when
something is wrong. Secrets are `SecretStr` and never printed. `.env.example` lists every variable.

| Variable | Meaning | Default |
|---|---|---|
| `ENV` | `local`, `dev`, `prod` | `local` |
| `LOG_LEVEL`, `LOG_FORMAT` | `INFO`; `json` or `console` | `INFO`, `json` |
| `LOG_PAYLOADS` | log request text for debugging. Refused when `ENV=prod` | `false` |
| `DATABASE_URL`, `DATABASE_POOL_MIN_SIZE`, `DATABASE_POOL_MAX_SIZE` | Postgres | required |
| `ALLOWED_PROVIDERS` | comma list, for example `bhashini,google` | `bhashini` |
| `DEFAULT_TRANSLATION_PROVIDER`, `DEFAULT_TRANSLATION_MODEL` | used only when a request omits them | none: the request must say |
| `DEFAULT_TRANSLITERATION_PROVIDER`, `DEFAULT_TRANSLITERATION_MODEL` | same, for transliteration | none |
| `BHASHINI_TOKEN`, `BHASHINI_URL`, `BHASHINI_TIMEOUT_SECONDS`, `BHASHINI_MAX_RETRIES`, `BHASHINI_MAX_BATCH_SIZE` | as in analytics-service today | token required when Bhashini is allowed |
| `BHASHINI_TRANSLATION_MODELS`, `BHASHINI_TRANSLITERATION_MODELS` | comma lists of allowed service ids, one list per task | the three translation models we compared; IndicXlit |
| `GOOGLE_PROJECT_ID`, `GOOGLE_LOCATION`, `GOOGLE_APPLICATION_CREDENTIALS` | service account | required when Google is allowed |
| `GOOGLE_TRANSLATION_MODELS`, `GOOGLE_TRANSLITERATION_MODELS`, `GOOGLE_MAX_BATCH_SIZE`, `GOOGLE_TIMEOUT_SECONDS`, `GOOGLE_MAX_RETRIES` | allowed models per task (the transliteration list is empty until spike S1 finds one), provider limits | `general/nmt`, empty, `50`, `60`, `3` |
| `MAX_ITEMS_PER_REQUEST`, `MAX_TEXT_CHARS`, `MAX_REQUEST_BYTES` | limits | `200`, `5000`, `1048576` |
| `MAX_CONCURRENT_PROVIDER_CALLS`, `REQUEST_TIMEOUT_SECONDS` | concurrency and overall timeout | `8`, `120` |
| `RATE_LIMIT_PER_MINUTE` | per calling service; `0` means off | `0` |
| `ENABLE_COMPARE` | enable `/v1/compare` | `false` |
| `REQUEST_LOG_DB`, `REQUEST_LOG_RETENTION_DAYS` | write the request log table; days to keep | `true`, `90` |
| `GLOSSARY_MAX_TERM_CHARS`, `GLOSSARY_EXPORT_MAX_ROWS`, `GLOSSARY_CACHE_SECONDS` | glossary limits; how long applied entries are cached | `100`, `5000`, `60` |

Startup checks: every provider in `ALLOWED_PROVIDERS` has its credentials; each default provider is allowed and each default model is
in that provider's allow-list; limits are positive; `LOG_PAYLOADS` is refused in prod.

## 8. Database (minimal)

Five small tables, one Alembic migration. No text of any request is stored.

```sql
CREATE TABLE tenants (
  id          text PRIMARY KEY,                 -- slug, for example 'mitra'
  name        text NOT NULL,
  is_active   boolean NOT NULL DEFAULT true,
  created_at  timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE calling_services (
  id                 uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  name               text NOT NULL UNIQUE,
  bearer_token_hash  char(64) NOT NULL UNIQUE,  -- sha-256 hex of the svc_ token
  is_active          boolean NOT NULL DEFAULT true,
  created_at         timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE calling_service_tenants (
  service_id  uuid NOT NULL REFERENCES calling_services(id),
  tenant_id   text NOT NULL REFERENCES tenants(id),
  PRIMARY KEY (service_id, tenant_id)
);
CREATE TABLE glossary_entries (
  id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id     text NOT NULL REFERENCES tenants(id),
  english_term  text NOT NULL,
  language      text NOT NULL,                  -- code from the template list
  native_term   text NOT NULL,
  also_ok       text[] NOT NULL DEFAULT '{}',   -- other correct English words (replace mode)
  wrong_english text[] NOT NULL DEFAULT '{}',   -- known wrong English words (replace mode)
  note          text,
  status        text NOT NULL DEFAULT 'draft'
                CHECK (status IN ('draft','ready','sent','accepted','rejected')),
  export_id     uuid,                           -- set when exported, cleared never
  created_at    timestamptz NOT NULL DEFAULT now(),
  updated_at    timestamptz NOT NULL DEFAULT now(),
  sent_at       timestamptz,
  UNIQUE (tenant_id, language, lower(english_term), native_term)
);
CREATE TABLE request_log (                       -- metadata only; written when REQUEST_LOG_DB=true
  request_id        text PRIMARY KEY,
  caller_trace_id   text,
  tenant_id         text NOT NULL,
  service_id        uuid NOT NULL,
  endpoint          text NOT NULL,
  provider          text,
  model             text,
  source_language   text,
  target_language   text,
  items             int  NOT NULL,
  chars             int  NOT NULL,
  failed_items      int  NOT NULL DEFAULT 0,
  http_status       int  NOT NULL,
  error_kind        text,
  latency_ms        int  NOT NULL,
  created_at        timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX ON request_log (tenant_id, created_at);
CREATE INDEX ON request_log (caller_trace_id);
```

A smaller option if you want fewer tables: one `service_tokens` table with a `tenant_ids text[]` column in place of the three auth
tables. I kept AI-Service's three because you asked for it to work like AI-Service.

A cleanup job (a CLI command run by cron, no worker process) deletes `request_log` rows older than `REQUEST_LOG_RETENTION_DAYS`.

## 9. Logging

- `structlog`, one JSON line per event; the request id, tenant and calling service are bound once in middleware and appear on every
  line of that request.
- One summary line per request: endpoint, provider, model, languages, items, chars, ok, failed, needs_review, latency, HTTP status, error
  kind. These are the same fields as `request_log`.
- Provider calls log provider, model, batch size, attempt, HTTP status and latency.
- Never logged: request or response text, the token, provider error bodies, glossary term text beyond its id, Google credentials.
  This is enforced by a test that runs requests through the service with a log capture and asserts that a marker text never appears.
- `LOG_PAYLOADS=true` (development only, refused in prod) adds the texts, for debugging with synthetic data.

## 10. Traceability

- Every request gets `request_id` (`req_` plus a sortable id). It is in the response body, in the `X-Request-ID` response header, in
  every log line and in `request_log`.
- The caller can send `X-Request-ID` or `trace.caller_trace_id` (for analytics-service: the Temporal workflow id or the submission id).
  We store it as `caller_trace_id` and log it, so one submission can be followed from the workflow log to the service log to the
  database row. A W3C `traceparent` header is passed through into the logs when present.
- Item `id`s are echoed back, so a result can be tied to the exact answer it came from.
- Each response states the provider, the model and the glossary version used; analytics-service stores the provider and model next
  to the translation (it already records the model per submission).
- `GET /v1/requests/{request_id}` (a read of `request_log`, no text, limited to the calling tenant) answers "what happened to this call".

## 11. Migrating analytics-service

The seam already exists: the engine in `app/services/translation/engine.py` talks to a `TranslatorClient` with `translate(texts, src,
tgt)` and `transliterate(texts, src, tgt)`, and `BhashiniClient` is one implementation. Steps:

1. Add `TaaSClient` (httpx, bearer token and tenant header, request id and trace id, retries only on 502, 503 and network errors) that
   implements the same protocol and maps item errors to our existing error kinds. Nothing else in the engine changes.
2. The persona `translation` block gains `service: "taas"` and the provider keys:
   `translation: {provider, model}` and `transliteration: {provider, model}`. It replaces the current `translation_model` and
   `transliteration_model` keys (validated at the boundary, like today; the existing keys are read for one release, then removed).
3. New environment variables in analytics-service: `TAAS_URL`, `TAAS_TOKEN`, `TAAS_TENANT_ID`, `TAAS_TIMEOUT_SECONDS`. The Bhashini
   variables there become unused once every persona is on `taas`.
4. Cut over per persona by changing the config, with the old path as the fallback for one release. Stored data does not change: the
   same `translated_message`, the same `meta_data.translation`, the same ids.
5. Verify with a real run on a small sample: the same answers through both paths, same English (the engine and the model are the same).
6. Send `options.glossary` from the persona config (`off`, `flag` or `replace`). A corrected or flagged item is stored through the existing
   cell statuses (`ok`, `needs_review`); the cell record in `meta_data.translation` gains a `glossary` marker (action and entry id, no text).

The Google Forms specific logic stays in analytics-service: the option dictionary, location columns, English pass-through, attempt
counting and the guard in front of extraction.

## 12. Where the code lives, and how it gets to its own repository

The question: develop in a new directory of this working tree, then push to a different repository. There are three ways to do that.

| Option | How it works | Good | Bad |
|---|---|---|---|
| A. A folder on a branch of this repo, split later | `translation-service/` is committed in this repo on a branch. At push time `git subtree split` cuts that folder out with its history and pushes it to the new repo | One repo while building | The folder is part of analytics-service's history. A careless merge or pull request ships it inside a release. The split is an extra step, and once split there are two copies to keep apart |
| **B. A folder here that is its own git repository (recommended)** | `translation-service/` gets its own `git init`. This repo ignores it through `.git/info/exclude` (a local file, nothing is committed). You push it to the new GitHub repo whenever you like | One place on disk and in the editor. Its own history from day one, so no splitting. Cannot leak into analytics-service by accident | A nested repository: the folder shows up empty to anyone cloning analytics-service, which is what we want |
| C. A sibling folder outside this repo | The same as B, but at `../translation-service` | The cleanest separation | Outside the editor's current workspace and the assistant's working directory, so tools need extra permission and you have two windows |

Recommendation: B. It gives what was asked (everything built here, pushed to a different repository) without any history surgery and without
risk to the analytics-service release branches.

How it works in practice with B:
1. You create an empty repository on GitHub for the service (the name and the organisation are your choice; the plan assumes
   `translation-service`).
2. We create `translation-service/` here and run `git init -b main` inside it. This repo is told to ignore the folder, locally.
3. All server code, tests, Docker files and docs are written in that folder. It imports nothing from `app/`. The existing
   `app/services/translation/` code is copied in as the starting point, not moved.
4. You make the commits in `translation-service/` yourself, as you do here. First push when you want (I suggest after phase 1, so CI
   can start): `git remote add origin <the new repo URL>` and `git push -u origin main`, run inside that folder.
5. The analytics-service side (the client, config keys, environment variables, tests) is done in this repo on its own branch off
   `release-1.4.1`, and goes through its usual pull request. It contains no server code.
6. To test them together, the service runs locally (Docker Compose in its folder) and analytics-service is pointed at it with
   `TAAS_URL=http://localhost:<port>`.
7. When the new repo is pushed and others have cloned it, the folder here can stay (ignored) or be deleted.

The two projects share no code. They share the API contract: the service exports `docs/openapi.json` on every change, and analytics-service
has a contract test that checks its client against a recorded request and response. CI of the new repo runs lint, unit tests,
tests with a Postgres service container, a check that `openapi.json` is up to date, and a Docker build.

## 13. Implementation plan

Estimates are working days for one engineer and are rough. The story's 16 to 18 December window covers this plan, not the build.

| Phase | Work | Output | Days |
|---|---|---|---|
| 0. Spikes | S1: Google (needs the credentials from section 15): which of our languages and pairs `nmt` supports; whether any Google API can transliterate; model names; quota. S2: send the questions of section 15 to the Bhashini team. The answers to Q1 to Q5 are already in section 2 | A short findings note | 1 |
| 1. Skeleton | Project layout, settings with fail-fast validation, Alembic migration, auth (token hash, tenant grant), `add_service.py`, request id and logging middleware, `/health`, `/ready`, Docker | A service that starts, authenticates and logs | 2 |
| 2. Bhashini and the core API | Provider interface and registry, Bhashini adapter, `/v1/translate`, `/v1/transliterate`, limits, error kinds, per-item isolation, `/v1/providers`, tests with a fake transport | Bhashini calls through the API, parity with today's client | 3 |
| 3. Google | Google adapter, language map, translate (and transliterate if S1 allows), `/v1/compare` | Provider switch by request body; side-by-side output | 2 |
| 4. Glossary | Table and API, status rules, export as xlsx, csv and json, header test against the template, `seed_glossary.py`, `flag` and `replace` modes with the rules of 6.4 and their tests | The first export file to send to Bhashini; corrections applied in the output | 3 |
| 5. Traceability and hardening | `request_log` and retention command, `GET /v1/requests/{id}`, trace headers, rate limit, log-redaction test, OpenAPI export, README and runbook | Production readiness | 2 |
| 6. analytics-service | `TaaSClient`, config keys, env vars, tests, per-persona cutover, small real run | Migration pull request | 2 |
| 7. First push and release | Push the folder to its repository (section 12), CI, tagged first release, deployment | A deployed service | 1 |

Total about 16 working days. Phases 2 and 3 can be done in parallel by two people after phase 1.

### Test approach

- Unit tests with fake provider transports; no real API call in CI.
- API tests with `httpx.AsyncClient` against the app: auth cases from 4.1, validation, partial failure, limits, provider and model
  allow-list, tenant isolation (a service cannot see another tenant's glossary).
- Postgres tests opt-in with an environment variable (the same convention as analytics-service), real SQL for the glossary and the
  request log.
- Contract test: the export header row equals the template's header row; the response schemas equal the checked-in OpenAPI.
- The log-redaction test of section 9.
- Glossary tests: every rule of 6.4 (word boundary and suffix, already-right output, known wrong output, neither, the "agriculture and business"
  case, several entries, `flag` against `replace`, an entry without `wrong_english`, draft entries never applied, tenant isolation).
- Manual smoke test with at most a handful of real Bhashini calls and a handful of real Google calls, never bulk.

## 14. Risks

| Risk | Mitigation |
|---|---|
| Google has no standalone transliteration | Per-task providers (D4); Bhashini IndicXlit keeps transliteration |
| Google coverage or quality is worse for some Indian languages | Spike S1 and `/v1/compare` on real answers before any persona uses it |
| Sending respondent text to a second company | Approved (D10). The service logs no text; a deployment can leave Google out of `ALLOWED_PROVIDERS`; tests use small samples only |
| A wrong glossary entry changes meaning | `replace` only swaps a recorded wrong word for a recorded right one, never when the output is already acceptable; entries need `ready` status set by a person; every correction is listed in the response and stored as a marker; `off` is the default |
| Bhashini's glossary format or rules differ from the template | The questions in section 15 go to the Bhashini team before the first send |
| Provider outage | No silent fallback; per-item `service` errors; the caller retries or switches provider |
| One more service to run and secure | Small surface, stateless text handling, same auth model as AI-Service, health and readiness endpoints |
| Cost of the paid Google API | `request_log` has the character counts per tenant and per provider; an optional monthly cap can be added in phase 5 |

## 15. Open items

Questions for the Bhashini team (the owner asked that these go to them, not be settled here):
1. Is the template used as it is: one sheet, the 23 language columns, one English term per row?
2. When one English term has two spellings in one language, how should they be written: two rows with the same English term, or both in one
   cell, and with which separator?
3. Our mistake is in the Indic to English direction (a Kannada word translated wrongly into English), but the template has English as the
   key. Is the glossary used for Indic to English as well as English to Indic?
4. Which models do the glossary entries apply to (`bhashini/bodhan/Indic-trans-v4`, `ai4bharat/indictrans-v2-all-gpu--t4`,
   `bhashini/iiith/nmt-all`)?
5. How do we send it, who reviews it, how long does it take, and how will we be told that entries were added (so we can mark them
   `accepted`)?
6. Any limits on the number of entries or the length of a term, and is there a way to test a glossary before it goes live?

What I need from you:
1. The name and organisation of the new GitHub repository, and your yes to option B in section 12 (or another option).
2. For Google (phase 0 and 3): a Google Cloud project with the Cloud Translation API enabled and billing on, and a service account key file.
   Give me the path to the key file on this machine, never its content, and keep it out of the repositories.
3. Who reviews glossary entries and marks them `ready` (a Kannada reader for the first entry).
4. The deployment target for the service (the same place as analytics-service, or another), needed by phase 7 only.

## 16. Differences between this plan and what was built

- Unsupported language pair: a 422 for the whole request, before any provider call (not a per-item `bad_request`).
- A provider quota failure of the whole call answers 503; 502 is for outage and rejected credentials. 429 is only our own rate limit.
- The response's glossary block is `{version, applied, flagged}` (the plan's example said `hits`).
- The glossary applies only to translations into English (`target_language` must be `en`, else 422), and the glossary `version` is
  `<latest update time>-<8 hex of a hash of the entries in use>`.
- Allow-lists are per task: `BHASHINI_TRANSLATION_MODELS`, `BHASHINI_TRANSLITERATION_MODELS`, `GOOGLE_TRANSLATION_MODELS`,
  `GOOGLE_TRANSLITERATION_MODELS` (empty: Google has no transliteration call).
- Export ids are deterministic (a hash of the exported content), so exporting unchanged entries again gives the same id; an edit to an
  entry clears its id, and only the latest content can be confirmed.
- Two entries with the same native term are evaluated together; each acts on its own wrong word.
- `GET /v1/requests/{request_id}` is limited to the calling tenant (no admin role).
- `core.execute_task` splits work into chunks of the provider's `batch_size` and `max_chars` and runs them in parallel under one
  service-wide limiter (`MAX_CONCURRENT_PROVIDER_CALLS`); a provider call that raises something unexpected fails only its chunk.
- `/docs`, `/redoc` and `/openapi.json` are served only when `ENV` is not `prod`.
- The rate limit (`RATE_LIMIT_PER_MINUTE`) is per calling service and applied after authentication (the key is the service id); before
  authentication only one shared window for requests whose `Authorization` header is not `Bearer svc_...` (10 times the setting).
- `MAX_REQUEST_BYTES` defaults to 8 MiB; a provider timeout may not exceed `REQUEST_TIMEOUT_SECONDS`.
- Not done yet: the analytics-service client (`TaaSClient`), a Docker image build check (no daemon was available), the glossary
  questions to the Bhashini team, Google credentials for a real Google call, and the first push to a GitHub repository.
