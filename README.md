<p align="center">
  <img src="docs/assets/elevate-logo.png" alt="ELEVATE - Education Leadership Platform by ShikshaLokam" width="320">
</p>

# TaaS: Translation as a Service

TaaS is a small FastAPI service that translates and transliterates Indian-language text through [Bhashini](https://bhashini.gov.in/). A calling
service sends a list of texts with a provider and a model and gets back one result per text, with failures reported per item. TaaS adds what the
providers do not have: tenant authentication, a glossary of corrections for words a model translates wrongly, structured logs and request records
that make every call traceable, and size and rate limits. It never stores request text. A Google Cloud Translation adapter is implemented but
switched off.

**Documentation: <https://elevate-project.github.io/TaaS/>**

## Features

- `POST /v1/translate` and `POST /v1/transliterate` for lists of texts; provider and model are chosen per request.
- Partial results: a bad or failing text is marked `failed` and does not fail the batch.
- Tenants and calling services with hashed bearer tokens; a service acts only for the tenants it is granted.
- A glossary per tenant that flags or fixes known wrong translations, and exports in the Bhashini glossary template (xlsx, csv, json).
- A request id on every response, your own trace id on every log line, and a metadata record (never text) of each call.
- Limits on items, text length and body size, a per-service rate limit, a request timeout and retries with backoff.
- An optional compare endpoint to check several models side by side.

## Quick start

You need Docker with Compose and a Bhashini (Dhruva) API token.

```bash
git clone https://github.com/ELEVATE-Project/TaaS.git
cd TaaS
export BHASHINI_TOKEN=<your-bhashini-token>
docker compose up --build
```

This builds the image from source and starts Postgres, creates the tables and starts the service on <http://localhost:8000>. In a second terminal,
create a tenant and a calling service (the token is printed once):

```bash
docker compose --profile tools run --rm admin create-tenant --id demo --name "Demo programme"
docker compose --profile tools run --rm admin create-service --name survey-analysis --tenant demo
```

Make a first call:

```bash
curl -s http://localhost:8000/v1/translate \
  -H "Authorization: Bearer <your-token>" -H "X-Tenant-Id: demo" -H "Content-Type: application/json" \
  -d '{"provider": "bhashini", "model": "bhashini/bodhan/Indic-trans-v4", "source_language": "hi", "target_language": "en",
       "items": [{"id": "answer-1", "text": "मुझे पढ़ना पसंद है"}]}'
```

```json
{"request_id": "req_01...", "provider": "bhashini", "model": "bhashini/bodhan/Indic-trans-v4", "source_language": "hi", "target_language": "en",
 "results": [{"id": "answer-1", "status": "ok", "text": "I like to study", "corrected": false, "glossary": []}],
 "usage": {"items": 1, "chars": 18, "failed": 0}, "glossary": {"applied": 0, "flagged": 0}}
```

To build the image on its own, run `docker build -t taas .`. TaaS is not published as a ready-made image. The
[Getting started](https://elevate-project.github.io/TaaS/getting-started/) page also covers running without Docker Compose.

## Configuration

Every setting is an environment variable (or a line in `.env`), checked at startup. [`.env.example`](.env.example) lists them all. The ones most
people change:

| Variable | Default | What it does |
|---|---|---|
| `DATABASE_URL` | none, required | Postgres URL, `postgresql+asyncpg://user:password@host:5432/database` |
| `BHASHINI_TOKEN` | none, required | Your Bhashini API token (secret) |
| `ALLOWED_PROVIDERS` | `bhashini` | Providers a request may use (`bhashini`, `google`) |
| `DEFAULT_TRANSLATION_PROVIDER`, `DEFAULT_TRANSLATION_MODEL` | empty | Used when a request names no provider and model |
| `MAX_ITEMS_PER_REQUEST` | `200` | Most items in one request |
| `MAX_TEXT_CHARS` | `5000` | Longest text; a longer one fails as an item |
| `REQUEST_TIMEOUT_SECONDS` | `120.0` | Time allowed for a whole request |
| `RATE_LIMIT_PER_MINUTE` | `0` (off) | Requests per minute per calling service |
| `ENABLE_COMPARE` | `false` | Switches on `POST /v1/compare` |
| `ENV`, `LOG_LEVEL`, `LOG_FORMAT` | `local`, `INFO`, `json` | Deployment kind and logging (`prod` removes `/docs` and refuses payload logging) |

The full reference, with types and secrets, is in the [Configuration](https://elevate-project.github.io/TaaS/configuration/) page.

## API

Every `/v1` call needs `Authorization: Bearer <token>` and `X-Tenant-Id: <tenant>`. Errors are `{"detail": "..."}`. Details and examples for each endpoint:
[API guide](https://elevate-project.github.io/TaaS/api/) and [API reference](https://elevate-project.github.io/TaaS/api/reference/).

| Method | Path | Purpose |
|---|---|---|
| POST | `/v1/translate` | Translate a list of texts |
| POST | `/v1/transliterate` | Transliterate a list of texts |
| GET | `/v1/providers` | Providers, models, languages, defaults and limits |
| POST | `/v1/compare` | Compare models side by side (off unless `ENABLE_COMPARE`) |
| POST, GET | `/v1/glossary/entries` | Create or list glossary entries |
| GET, PATCH, DELETE | `/v1/glossary/entries/{id}` | Read, change or delete an entry |
| GET | `/v1/glossary/export` | Export entries as xlsx, csv or json |
| POST | `/v1/glossary/export/confirm` | Mark an export as sent |
| GET | `/v1/requests/{request_id}` | Metadata of one earlier call |
| GET | `/health`, `/ready` | Liveness and readiness (no authentication) |

## Development

Python 3.10 or newer.

```bash
python -m venv .venv && . .venv/bin/activate
pip install -e ".[dev]"
cp .env.example .env                       # put your Bhashini token into BHASHINI_TOKEN
docker compose up -d db                    # Postgres on 127.0.0.1:5433
alembic upgrade head
uvicorn translation_service.main:create_app --factory --reload
```

```bash
pytest                                     # everything that needs no database
export TAAS_TEST_DATABASE_URL=postgresql+asyncpg://postgres:postgres@localhost:5432/postgres
pytest                                     # plus the Postgres tests
ruff check src tests scripts
translation-service export-openapi docs/openapi.json            # regenerate the API description
translation-service export-openapi docs/openapi.json --check    # fail when it is out of date
```

The Postgres tests create and drop their own scratch databases in that server, so point the variable at a server where that is harmless. No test
calls a real provider: they use fake transports and invented texts. CI (`.github/workflows/ci.yml`) runs lint, the tests on Python 3.10 and 3.12,
the OpenAPI check and a Docker build.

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
  tracing.py         request id, caller trace id, per-request summary
  limits.py          body size and rate limits
  request_log.py     the request_log table: write a row, purge old rows
  cli.py             translation-service command (purge-request-log, export-openapi)
  api/               routes: translate, compare, glossary, health, requests
  providers/         the Provider interface, the registry, Bhashini, Google, language tables
  glossary/          entries, matching, rules, export in the Bhashini template format
  db/                models, sessions, Alembic migrations
scripts/             add_service.py (tenants, services, tokens), seed_glossary.py
tests/               pytest suite
docs/                the documentation site (Markdown, built with MkDocs); openapi.json is generated
Dockerfile  docker-compose.yml  alembic.ini  .env.example  constraints.txt
```

## Contributing

Issues and pull requests are welcome at <https://github.com/ELEVATE-Project/TaaS>. Run the tests and `ruff check` before you open a pull request, and
use only invented text in tests and examples. If you change an endpoint, regenerate `docs/openapi.json`; if you add a setting, add it to
`.env.example`, `docker-compose.yml` and `docs/configuration.md` (a test checks that they agree).

## Licence

MIT. See [LICENSE](LICENSE).
