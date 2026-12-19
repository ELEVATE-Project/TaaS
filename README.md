# translation-service

Translation as a Service (TaaS): one HTTP API that translates and transliterates Indian-language text through Bhashini and Google
Cloud Translation. Callers (for example analytics-service) send a list of texts with a provider and a model and get back one result per
text, with partial failures reported per item. The service adds what the providers do not have: tenant authentication, a glossary of
corrections for Bhashini that is exported in Bhashini's template format, structured logs and a request log that make every call
traceable, and size and rate limits. It never stores request text.

## Architecture

```
  analytics-service  --HTTPS-->  translation-service (FastAPI)  --+--> Bhashini (Dhruva pipeline)
  other callers                    |                              +--> Google Cloud Translation v3
                                   +--> Postgres (tenants, tokens, glossary, request log)
```

A request passes through two middlewares (request context and logging, then the body size limit), the route, authentication
(`Authorization` and `X-Tenant-Id`, followed by the per-service rate limit), the provider registry and the glossary. One summary line is
logged per request, and a metadata row is written to `request_log` for every call that got past authentication, including one refused with
429 by the per-service rate limit (a request rejected before that, with 400, 401, 403, 413 or the 429 of the shared unauthenticated window, is
in the log lines only).

## Quick start: local

Needs Python 3.10 or newer and a Postgres. The compose file gives you one on `127.0.0.1:5433`.

```
python -m venv .venv && . .venv/bin/activate
pip install -e ".[dev]"
cp .env.example .env                 # then put your Bhashini token into BHASHINI_TOKEN
docker compose up -d db
alembic upgrade head
uvicorn translation_service.main:create_app --factory --reload
```

The service is on http://localhost:8000. `alembic` and the scripts read `DATABASE_URL` from the same `.env` file (the environment wins over it). Outside production (`ENV` is not `prod`) the interactive API description is on `/docs`, `/redoc`
and `/openapi.json`, without authentication; in production those three paths do not exist.

## Quick start: Docker

```
export BHASHINI_TOKEN=...            # from your shell; it has no default anywhere
docker compose up --build
```

`docker compose` stops with a message when `BHASHINI_TOKEN` is not set (it checks the whole file, so every compose command needs it).
This starts Postgres (named volume `taas-pgdata`), runs `alembic upgrade head` once (it gets `DATABASE_URL` only), and then starts the
service on port 8000 (`PORT` changes it). Everything else has a safe local default and can be overridden through the host environment or a
`.env` file. The image installs the dependency versions pinned in `constraints.txt`.

Google is implemented but switched off and not verified against the real service (see `docs/enabling-google.md` for what is needed
and how to switch it on). To use it, the key file must be inside the container: put it in `credentials/` (ignored by git and by the image build) and mount it
with a `docker-compose.override.yml`:

```yaml
services:
  app:
    volumes:
      - ./credentials/google-key.json:/run/secrets/google-key.json:ro
```

then set `ALLOWED_PROVIDERS=bhashini,google`, `GOOGLE_PROJECT_ID=...` and `GOOGLE_APPLICATION_CREDENTIALS=/run/secrets/google-key.json`.
The container user has uid 10001, so the file must be readable by it.

## Create a tenant and a calling service

There is no API for this: tokens are issued by someone with access to the database (`DATABASE_URL`).

```
python scripts/add_service.py create-tenant --id mitra --name "Mitra"
python scripts/add_service.py create-service --name analytics-service --tenant mitra
python scripts/add_service.py grant --service analytics-service --tenant katha
python scripts/add_service.py revoke --service analytics-service --tenant katha
python scripts/add_service.py rotate-token --service analytics-service
python scripts/add_service.py list
```

With Docker, the `admin` service of the `tools` profile runs the script with only `DATABASE_URL` and no provider token:
`docker compose --profile tools run --rm admin list` (compose still wants `BHASHINI_TOKEN` to be set to anything for this command, because it
checks the whole file; the value is not passed on). A token (`svc_...`) is printed once when it is created or
rotated; only its SHA-256 hash is stored. See `docs/runbook.md` for rotation.

## Authentication

Every `/v1` endpoint needs two headers (`/health` and `/ready` need none, and neither do `/docs`, `/redoc` and `/openapi.json`, which exist only
when `ENV` is not `prod`):

| Header | Meaning |
|---|---|
| `Authorization: Bearer svc_<token>` | names the calling service |
| `X-Tenant-Id: <tenant slug>` | the tenant it acts for; must be granted to that service |

Optional headers: `X-Request-ID` is a trace id of yours (1 to 200 printable ASCII characters), stored as `caller_trace_id` and logged
(the response header `X-Request-ID` is always the service's own `req_...` id); `traceparent` is logged as a field.

## Examples

```
export TAAS=http://localhost:8000
export TOKEN=svc_...                 # from add_service.py
```

Translate (the provider and model are in the body; `options.glossary` is `off`, `flag` or `replace`):

```
curl -s $TAAS/v1/translate \
  -H "Authorization: Bearer $TOKEN" -H "X-Tenant-Id: mitra" -H "X-Request-ID: workflow-123" \
  -H "Content-Type: application/json" \
  -d '{
    "provider": "bhashini",
    "model": "bhashini/bodhan/Indic-trans-v4",
    "source_language": "kn",
    "target_language": "en",
    "items": [{"id": "sub-1:4", "text": "ವ್ಯವಸಾಯ"}],
    "options": {"glossary": "replace"}
  }'
```

The answer has one result per item, in `results`, each with the item `id`, a `status` (`ok`, `failed` or `needs_review`) and the `text`
or an `error` (`kind`, `message`); plus `request_id`, `provider`, `model`, `usage` (`items`, `chars`, `failed`) and `glossary`.

Transliterate (same shape, without `options`):

```
curl -s $TAAS/v1/transliterate \
  -H "Authorization: Bearer $TOKEN" -H "X-Tenant-Id: mitra" -H "Content-Type: application/json" \
  -d '{"provider": "bhashini", "model": "ai4bharat/indicxlit--cpu-fsv2", "source_language": "en", "target_language": "kn",
       "items": [{"id": "a", "text": "namaste"}]}'
```

What this deployment offers (providers, models, languages, limits):

```
curl -s $TAAS/v1/providers -H "Authorization: Bearer $TOKEN" -H "X-Tenant-Id: mitra"
```

Glossary: add an entry, export the ready entries in the Bhashini template format, then confirm the export once the file was sent:

```
curl -s $TAAS/v1/glossary/entries \
  -H "Authorization: Bearer $TOKEN" -H "X-Tenant-Id: mitra" -H "Content-Type: application/json" \
  -d '{"english_term": "farming", "language": "kn", "native_term": "ವ್ಯವಸಾಯ", "also_ok": ["agriculture"], "wrong_english": ["business"]}'

curl -s "$TAAS/v1/glossary/export?format=xlsx&status=ready" \
  -H "Authorization: Bearer $TOKEN" -H "X-Tenant-Id: mitra" -D headers.txt -o bhashini-glossary.xlsx   # the export id is in X-Export-Id

curl -s $TAAS/v1/glossary/export/confirm \
  -H "Authorization: Bearer $TOKEN" -H "X-Tenant-Id: mitra" -H "Content-Type: application/json" \
  -d '{"export_id": "<the X-Export-Id value>"}'
```

What to send Bhashini's team, and what the glossary rules are: `docs/bhashini-glossary-message.md`. The glossary entries, their statuses and
the export are described in the design (`docs/design-and-plan.md`, section 6).
The status machine, every 409 case, the export id rule and the matching limits are in [docs/glossary.md](docs/glossary.md). The message to send to the Bhashini team about the glossary is in [docs/bhashini-glossary-message.md](docs/bhashini-glossary-message.md).
A `409` from the glossary API means the entry already exists (it names the other entry), an entry's status cannot change that way (for
example it can only become `sent` through the export confirmation), a term of an entry that is already `ready`, `sent` or `accepted`
cannot be edited, or an entry that is not a draft or rejected one cannot be deleted.

What happened to one call (metadata only; your own tenant's requests):

```
curl -s $TAAS/v1/requests/req_01J... -H "Authorization: Bearer $TOKEN" -H "X-Tenant-Id: mitra"
```

Probes (no authentication): `GET /health` (the process is up) and `GET /ready` (the database is reachable and migrated, and a provider is
configured).

## Errors

Whole-request problems are HTTP errors with `{"detail": "..."}`. Problems with one text come back inside a `200` response, as
`status: "failed"` with an `error.kind`.

| Status | When | Detail |
|---|---|---|
| 400 | no `X-Tenant-Id` | `Missing X-Tenant-Id header.` |
| 401 | no or malformed `Authorization` header | `Missing or malformed Authorization header.` |
| 401 | unknown token, or the service is inactive | `Invalid bearer token.` |
| 403 | tenant unknown, inactive or not granted to this service | `Service is not authorised to act on behalf of tenant '<id>'.` |
| 404 | unknown id (request log, glossary), or one that belongs to another tenant | names what was not found |
| 409 | glossary conflict: duplicate entry, a status change that is not allowed, editing the terms of an entry past `draft`/`rejected`, deleting an entry that is not `draft` or `rejected` | says which |
| 413 | body larger than `MAX_REQUEST_BYTES` (checked before authentication, on every path) | `Request body too large.` |
| 422 | invalid body, unknown provider or model, a language pair the model does not support (for the whole request, before any provider call) | either a list `[{loc, msg, type}]` for an invalid body (the offending input is never echoed back) or one message string |
| 429 | more than `RATE_LIMIT_PER_MINUTE` requests in a minute from one calling service, counted after it authenticates (`Retry-After` header); also a shared window of 10 times that for requests whose `Authorization` header is not `Bearer svc_...` | `Rate limit exceeded.` |
| 500 | unexpected error (the message never contains request text) | `Internal server error.` |
| 502 | a provider failed for the whole call after its retries | a safe message |
| 503 | no provider available for the request; the database cannot be reached (`Database unavailable.`); also `/ready` when not ready | a safe message |

Item error kinds: `bad_request` (that text is not accepted, for example it is too long; retrying is futile), `service` (provider failure
after retries), `auth` (the provider rejected our credentials), `quota` (the provider's rate limit or quota).

`GET /v1/requests/{id}` answers 404 for an id that is not 1 to 64 letters, digits, `_` or `-`, like an unknown id.

Every response the application produces, including errors, has an `X-Request-ID` header. Protocol errors that uvicorn rejects itself (an
invalid `Content-Length`, for example) do not reach the application and have none.

## Configuration

Every setting is an environment variable, validated at startup. `.env.example` lists them all with their defaults and marks the secrets;
`docs/configuration.md` explains each one.

## Operations

`docs/runbook.md`: start, migrate, rotate a token, read the logs by request id, purge the request log, what happens when a provider is down,
adding a provider.

```
translation-service purge-request-log [--days N]        # delete request_log rows older than the retention period
translation-service export-openapi docs/openapi.json    # write the API description (add --check to fail when it is stale)
```

## Tests

```
pytest                                 # everything that needs no database
export TAAS_TEST_DATABASE_URL=postgresql+asyncpg://postgres:postgres@localhost:5432/postgres
pytest                                 # plus the Postgres tests
ruff check src tests scripts
```

The Postgres tests create their own scratch database inside that server for each test and drop it afterwards; point the variable at a
server where creating databases is harmless. No test calls a real provider: they use fake transports and synthetic texts.
CI (`.github/workflows/ci.yml`) runs lint, the tests on Python 3.10 and 3.12 against a Postgres container, the check that
`docs/openapi.json` is current, and a Docker build. `constraints.txt` (from `pip freeze` of the Python 3.12 development environment) pins
the dependency versions of the image and of the 3.12 CI jobs; the 3.10 job resolves its own.

## Repository layout

```
src/translation_service/
  main.py            create_app(): settings, middleware, routers
  config.py          Settings: every environment variable, validated at startup
  auth.py            bearer token -> calling service -> tenant
  schemas.py         request and response models of translate and transliterate
  core.py            runs a task on a provider for a list of items, with partial failures
  errors.py          error kinds and HTTP errors
  log.py             structured logging and redaction
  tracing.py         request id, caller trace id, per-request summary line
  limits.py          body size and rate limits
  request_log.py     the request_log table: write a row, purge old rows
  cli.py             translation-service command (purge-request-log, export-openapi)
  api/               routes: translate, compare, glossary, health, requests
  providers/         the Provider interface, the registry, Bhashini, Google, language tables
  glossary/          entries, matching, rules, export in the Bhashini template format
  db/                models, sessions, Alembic migrations
scripts/             add_service.py (tenants, services, tokens), seed_glossary.py
tests/               pytest suite
docs/                configuration.md, runbook.md
Dockerfile  docker-compose.yml  alembic.ini  .env.example  constraints.txt
```

## Security notes

- Request texts, tokens, the Authorization header, provider error bodies and Google credentials are never written to a log or to the
  database. Log fields with sensitive names are redacted before output, and a test sends a marker text through the service and asserts it
  never appears in the logs.
- Tokens are stored as SHA-256 hashes and shown once. The rate limiter never sees a token: it counts by service id after authentication.
- `LOG_PAYLOADS=true` writes texts to the logs; it is for developer machines with synthetic data and the service refuses it when `ENV=prod`.
- Secrets live in the environment of the process (`DATABASE_URL`, `BHASHINI_TOKEN`, the path of the Google key file). Keep them out of the
  repository; `.env` is ignored by git and by the Docker build.
- The container runs as an unprivileged user. Run the service behind TLS (a load balancer or reverse proxy): it speaks plain HTTP.
- The rate limiter counts per process; it protects against a runaway caller, it is not a quota system. It counts per calling service after
  authentication, so nothing an attacker chooses becomes a key; requests whose header is not `Bearer svc_...` share one coarse window
  (`src/translation_service/limits.py` explains the design).
- The API description (`/docs`, `/redoc`, `/openapi.json`) is served only when `ENV` is not `prod`.

## Things to know in production

- Work that a client abandons by disconnecting is not cancelled: provider calls already started run to completion, bounded by
  `REQUEST_TIMEOUT_SECONDS`.
- uvicorn has no header or body read timeout: put a reverse proxy with timeouts in front of the service.
- The body of a request is parsed before authentication, so an unauthenticated `POST` with malformed JSON gets `422` and costs parse time
  up to `MAX_REQUEST_BYTES`. The size limit and the shared unauthenticated rate window bound this.
- `docker compose stop` waits up to 130 seconds and uvicorn up to 125 seconds for running requests, because a request may take up to
  `REQUEST_TIMEOUT_SECONDS` (120 by default).
