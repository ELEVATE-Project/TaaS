# Configuration

TaaS is configured only through environment variables. Set them in the process environment, or in a `.env` file in the working directory
(a variable in the environment wins over the file). The service reads them once at startup and checks them as a whole: a wrong value stops it
with a message that names the variable. Secret values and texts are never printed; a few messages for plain numbers (for example the two
pool sizes) do show them.

The file [`.env.example`](https://github.com/ELEVATE-Project/TaaS/blob/main/.env.example) lists every variable with its default and a one-line
description. Copy it to `.env` and change what you need.

Conventions:

- Lists are comma-separated text (`bhashini,google`). Blanks around items are ignored, empty items are dropped and duplicates are removed.
- Booleans are `true` or `false`. Numbers of seconds may have decimals.
- **Secret** means the value must never be committed, logged or pasted into a ticket. Secrets are held in memory as secret values and never printed.
- "Required" means the service does not start without it.

With Docker Compose, put the variables in your shell or in a `.env` file next to `docker-compose.yml`. The compose file passes every setting to the
service with its default, so you only set what you want to change.

**One exception: `DATABASE_URL`.** Compose ignores a `DATABASE_URL` in your shell or `.env`. It builds the URL from `POSTGRES_USER`, `POSTGRES_PASSWORD`
and `POSTGRES_DB` for the bundled `db` container and gives that URL to the `app`, `migrate` and `admin` services. To use an external database
instead, put the URL in a `docker-compose.override.yml` for **all three** services. If `migrate` is left out, the migration runs against the bundled
database. If `admin` (the `tools` profile, used for tenants and tokens) is left out, the tenants and tokens you create go into the bundled database and
the app never sees them:

```yaml
services:
  app:
    environment:
      DATABASE_URL: postgresql+asyncpg://taas:<password>@db.example.internal:5432/taas
  migrate:
    environment:
      DATABASE_URL: postgresql+asyncpg://taas:<password>@db.example.internal:5432/taas
  admin:
    environment:
      DATABASE_URL: postgresql+asyncpg://taas:<password>@db.example.internal:5432/taas
```

## What you will most likely change

### Point it at your database

| Variable | Why |
|---|---|
| `DATABASE_URL` | Required. `postgresql+asyncpg://user:password@host:5432/database`. Special characters in the password must be percent-encoded. Run `alembic upgrade head` against this database before the first start |
| `DATABASE_POOL_MIN_SIZE`, `DATABASE_POOL_MAX_SIZE` | Connection pool size (default 1 and 10). Raise the maximum if many requests wait for a connection |

### Choose providers and models

| Variable | Why |
|---|---|
| `BHASHINI_TOKEN` | Required while `bhashini` is allowed. Your Bhashini (Dhruva) API token. Secret |
| `ALLOWED_PROVIDERS` | Which providers requests may use. Default `bhashini`. Add `google` only after reading [Enabling Google](enabling-google.md) |
| `DEFAULT_TRANSLATION_PROVIDER`, `DEFAULT_TRANSLATION_MODEL` | What `/v1/translate` uses when a request names no provider and model. Empty by default, which makes callers name them. Set both or neither |
| `DEFAULT_TRANSLITERATION_PROVIDER`, `DEFAULT_TRANSLITERATION_MODEL` | The same for `/v1/transliterate`. `/v1/transliterate-translate` uses the translation and the transliteration defaults together |
| `DEFAULT_DETECTION_PROVIDER`, `DEFAULT_DETECTION_MODEL` | The same for `/v1/detect-language` |
| `BHASHINI_TRANSLATION_MODELS`, `BHASHINI_TRANSLITERATION_MODELS`, `BHASHINI_DETECTION_MODELS` | The models a request may name. Remove one to forbid it. See [Providers and models](providers.md) |

### Set limits and timeouts

| Variable | Default | Why |
|---|---|---|
| `MAX_ITEMS_PER_REQUEST` | `200` | Most items in one request; more is a `422` |
| `MAX_TEXT_CHARS` | `5000` | Longest text; a longer one fails as a single item |
| `MAX_REQUEST_BYTES` | `8388608` | Largest body (8 MiB); more is a `413` |
| `REQUEST_TIMEOUT_SECONDS` | `120.0` | How long a whole request may take. Must not be below `BHASHINI_TIMEOUT_SECONDS` or `GOOGLE_TIMEOUT_SECONDS` |
| `BHASHINI_TIMEOUT_SECONDS`, `BHASHINI_MAX_RETRIES` | `60.0`, `3` | How long to wait for one Bhashini call, and how often to retry it |
| `MAX_CONCURRENT_PROVIDER_CALLS` | `8` | Calls to one provider running at once, per process |

If you raise `REQUEST_TIMEOUT_SECONDS`, also raise the stop grace period of the container (`stop_grace_period` in the compose file and
`--timeout-graceful-shutdown` in the Dockerfile) above it, so that a running request can finish when the service is stopped.

### Protect it with rate limits

| Variable | Default | Why |
|---|---|---|
| `RATE_LIMIT_PER_MINUTE` | `0` (off) | Requests per minute for each calling service. Over it, callers get `429` with `Retry-After`. The count is per process |

### Control logging and what is recorded

| Variable | Default | Why |
|---|---|---|
| `ENV` | `local` | `local`, `dev` or `prod`. `prod` refuses `LOG_PAYLOADS=true` and removes `/docs`, `/redoc` and `/openapi.json` |
| `LOG_LEVEL` | `INFO` | `DEBUG`, `INFO`, `WARNING` or `ERROR` |
| `LOG_FORMAT` | `json` | `json` for a log shipper, `console` for reading in a terminal |
| `LOG_PAYLOADS` | `false` | Development only: writes request texts to the logs. Use invented data only |
| `REQUEST_LOG_DB` | `true` | Store one metadata record per authenticated call (never text) |
| `REQUEST_LOG_RETENTION_DAYS` | `90` | How long `translation-service purge-request-log` keeps records |

### Switch on the compare endpoint

| Variable | Default | Why |
|---|---|---|
| `ENABLE_COMPARE` | `false` | Turns `POST /v1/compare` on, for side-by-side quality checks of models |
| `COMPARE_MAX_ITEMS`, `COMPARE_MAX_TARGETS` | `20`, `4` | Limits of one compare request |

### Glossary behaviour

| Variable | Default | Why |
|---|---|---|
| `GLOSSARY_CACHE_SECONDS` | `60` | How long applied entries are cached. A change made through another process shows up after at most this long; `0` disables the cache |
| `GLOSSARY_MAX_TERM_CHARS` | `100` | Longest term or word in an entry |
| `GLOSSARY_EXPORT_MAX_ROWS` | `5000` | Most rows in one export |

A minimal `.env` for a production-like setup:

```bash
ENV=prod
DATABASE_URL=postgresql+asyncpg://taas:<password>@db.example.internal:5432/taas
BHASHINI_TOKEN=<your-bhashini-token>
DEFAULT_TRANSLATION_PROVIDER=bhashini
DEFAULT_TRANSLATION_MODEL=bhashini/iiith/nmt-all
RATE_LIMIT_PER_MINUTE=120
```

## Reference: every variable

### Service

| Variable | Default | Type | Secret | Meaning |
|---|---|---|---|---|
| `ENV` | `local` | `local`, `dev`, `prod` | no | Deployment kind. With `prod`, `LOG_PAYLOADS=true` is refused and `/docs`, `/redoc` and `/openapi.json` are not served. |
| `LOG_LEVEL` | `INFO` | `DEBUG`, `INFO`, `WARNING`, `ERROR` | no | Minimum level that is logged. |
| `LOG_FORMAT` | `json` | `json`, `console` | no | `json` (one object per line, for a log shipper) or `console` (readable, for a terminal). |
| `LOG_PAYLOADS` | `false` | boolean | no | Development only. Lets `text`, `texts`, `items` and `payload` fields into the logs, for debugging with synthetic data. Tokens, authorization headers and passwords stay hidden. Refused when `ENV=prod`. |

### Database

| Variable | Default | Type | Secret | Meaning |
|---|---|---|---|---|
| `DATABASE_URL` | none, required | text | yes (holds the password) | Postgres with the asyncpg driver: `postgresql+asyncpg://user:password@host:5432/database`. Any other scheme is refused. |
| `DATABASE_POOL_MIN_SIZE` | `1` | integer | no | Connections kept open. At least 1 and not above the maximum. |
| `DATABASE_POOL_MAX_SIZE` | `10` | integer | no | Most connections the pool opens. At least 1. |

### Providers and defaults

| Variable | Default | Type | Secret | Meaning |
|---|---|---|---|---|
| `ALLOWED_PROVIDERS` | `bhashini` | list | no | Providers this deployment may use: `bhashini`, `google`. At least one; an unknown name is refused. Each listed provider needs its credentials below. |
| `DEFAULT_TRANSLATION_PROVIDER` | empty | text | no | Provider used by `/v1/translate` when the request names none. Empty means the request must name provider and model. |
| `DEFAULT_TRANSLATION_MODEL` | empty | text | no | Model that goes with it. Set both or neither; the provider must be allowed and the model must be in its translation list. |
| `DEFAULT_TRANSLITERATION_PROVIDER` | empty | text | no | The same for `/v1/transliterate`. |
| `DEFAULT_TRANSLITERATION_MODEL` | empty | text | no | The same for `/v1/transliterate`. |
| `DEFAULT_DETECTION_PROVIDER` | empty | text | no | Provider used by `/v1/detect-language` when the request names none. Empty means the request must name provider and model. |
| `DEFAULT_DETECTION_MODEL` | empty | text | no | Model that goes with it. Set both or neither; the model must be in the provider's detection list. Bhashini detection is not stable: see [Providers and models](providers.md). |

### Bhashini

| Variable | Default | Type | Secret | Meaning |
|---|---|---|---|---|
| `BHASHINI_TOKEN` | empty | text | yes | Dhruva API token. Required when `bhashini` is in `ALLOWED_PROVIDERS`. With `docker compose` it must be set in your shell (there is no default). |
| `BHASHINI_URL` | `https://dhruva-api.bhashini.gov.in/services/inference/pipeline` | URL | no | Pipeline endpoint. Must be `https://`. |
| `BHASHINI_TIMEOUT_SECONDS` | `60.0` | number | no | Seconds to wait for one call. Greater than 0. |
| `BHASHINI_MAX_RETRIES` | `3` | integer | no | Retries after a 5xx, 408, 429 or network error. `0` means none. |
| `BHASHINI_MAX_BATCH_SIZE` | `10` | integer | no | Texts sent in one call. At least 1. |
| `BHASHINI_TRANSLATION_MODELS` | `bhashini/bodhan/Indic-trans-v4,ai4bharat/indictrans-v2-all-gpu--t4,bhashini/iiith/nmt-all` | list | no | Translation models a request may name. |
| `BHASHINI_TRANSLITERATION_MODELS` | `ai4bharat/indicxlit--cpu-fsv2` | list | no | Transliteration models a request may name. The two Bhashini lists must not both be empty. A model must be one the service has a language table for. |
| `BHASHINI_DETECTION_MODELS` | `bhashini/iiiith/indic-lang-detection-all,bhashini/indic-lang-detection-all,bhashini/indic/tld` | list | no | Language detection models a request may name. None of the three is reliable on its own; the [measured results](providers.md#measured-on-real-answers) show how they differ. |

### Google Cloud Translation

Google is implemented but switched off by default and not verified against the real service. [Enabling Google](enabling-google.md) says what is needed.

| Variable | Default | Type | Secret | Meaning |
|---|---|---|---|---|
| `GOOGLE_PROJECT_ID` | empty | text | no | Required when `google` is in `ALLOWED_PROVIDERS`. |
| `GOOGLE_LOCATION` | `global` | text | no | Translation location. Not empty. |
| `GOOGLE_APPLICATION_CREDENTIALS` | empty | path | the file is | Path of the service account key file (the path, never the content). Required when `google` is allowed, and the file must exist. |
| `GOOGLE_TRANSLATION_MODELS` | `general/nmt` | list | no | Translation models a request may name. |
| `GOOGLE_TRANSLITERATION_MODELS` | empty | list | no | Transliteration models a request may name; empty because Google offers none. The two Google lists must not both be empty. |
| `GOOGLE_DETECTION_MODELS` | `language-detection/default` | list | no | Language detection models a request may name. |
| `GOOGLE_MAX_BATCH_SIZE` | `50` | integer | no | Texts sent in one call. At least 1. |
| `GOOGLE_TIMEOUT_SECONDS` | `60.0` | number | no | Seconds to wait for one call. Greater than 0. |
| `GOOGLE_MAX_RETRIES` | `3` | integer | no | Retries after a retryable error. `0` means none. |

With Docker, the key file must exist inside the container, so the path is a path in the container and the file has to be mounted. Put the
key in `credentials/` (ignored by git and by the image build) and add a `docker-compose.override.yml`:

```yaml
services:
  app:
    volumes:
      - ./credentials/google-key.json:/run/secrets/google-key.json:ro
```

with `ALLOWED_PROVIDERS=bhashini,google`, `GOOGLE_PROJECT_ID=<your-project-id>` and `GOOGLE_APPLICATION_CREDENTIALS=/run/secrets/google-key.json`. The
container runs as uid 10001, so the file must be readable by that user.

### Limits

| Variable | Default | Type | Secret | Meaning |
|---|---|---|---|---|
| `MAX_ITEMS_PER_REQUEST` | `200` | integer | no | Most items in one request. At least 1. |
| `MAX_TEXT_CHARS` | `5000` | integer | no | Longest text. A longer one fails as an item (`bad_request`) without a provider call. |
| `MAX_REQUEST_BYTES` | `8388608` | integer | no | Largest body (8 MiB; 200 items of 5000 characters of Indic text is about 3 MB). A larger one gets 413 on every path (a client that escapes non-ASCII characters in its JSON, such as Python's `json.dumps` default, sends 6 bytes for every Indic character, so a full batch of 200 x 5000 characters is about 6 MB), judged by `Content-Length` and by the bytes actually read. |
| `MAX_CONCURRENT_PROVIDER_CALLS` | `8` | integer | no | Provider calls in flight at once, per process and per provider. |
| `REQUEST_TIMEOUT_SECONDS` | `120.0` | number | no | Seconds a whole request may take. Greater than 0, and not below `BHASHINI_TIMEOUT_SECONDS` or `GOOGLE_TIMEOUT_SECONDS`. |
| `RATE_LIMIT_PER_MINUTE` | `0` | integer | no | Requests per minute per calling service (a fixed one-minute window; 429 with `Retry-After` above it). `0` means off. The count is kept in the memory of each process, so with several workers or containers the effective limit is this number times the number of processes. It is counted per calling service (by service id) after authentication succeeds, so nothing the caller chooses becomes a key. Requests whose `Authorization` header is not `Bearer svc_<token>` share one extra window of 10 times this number per minute. `/health` and `/ready` are never limited. |
| `PROVIDER_RETRY_BACKOFF_SECONDS` | `1.0` | number | no | Wait before the first retry of a provider call; it doubles with each retry. `0` means no wait. |

### Compare (quality checks)

| Variable | Default | Type | Secret | Meaning |
|---|---|---|---|---|
| `ENABLE_COMPARE` | `false` | boolean | no | Switches `/v1/compare` on. While it is off the endpoint answers 404. |
| `COMPARE_MAX_ITEMS` | `20` | integer | no | Most items in one compare request. At least 1. |
| `COMPARE_MAX_TARGETS` | `4` | integer | no | Most provider and model targets in one compare request. At least 1. |

### Request log

| Variable | Default | Type | Secret | Meaning |
|---|---|---|---|---|
| `REQUEST_LOG_DB` | `true` | boolean | no | Write one row of metadata (never text) per call that got past authentication to the `request_log` table (requests rejected earlier, with 400, 401, 403, 413 or 429, have none). The write is cut off after 2 seconds. Without it `GET /v1/requests/{request_id}` finds nothing; the log lines are written either way. |
| `REQUEST_LOG_RETENTION_DAYS` | `90` | integer | no | Days to keep rows. `translation-service purge-request-log` deletes older ones (that command reads only this and `DATABASE_URL`). At least 1. |

### Glossary

| Variable | Default | Type | Secret | Meaning |
|---|---|---|---|---|
| `GLOSSARY_MAX_TERM_CHARS` | `100` | integer | no | Longest glossary term. At least 1. |
| `GLOSSARY_EXPORT_MAX_ROWS` | `5000` | integer | no | Most rows in one export. At least 1. |
| `GLOSSARY_CACHE_SECONDS` | `60` | integer | no | Seconds that applied entries are cached; a change shows up in the output after at most this long. `0` means no cache. |

## Variables that are not settings

`docker-compose.yml` also reads `POSTGRES_USER`, `POSTGRES_PASSWORD`, `POSTGRES_DB` (all `taas` by default), `POSTGRES_HOST_PORT`
(`5433`) and `PORT` (`8000`) from the host environment. They configure the compose stack, not the service. The compose file builds
`DATABASE_URL` from the `POSTGRES_*` values and takes `BHASHINI_TOKEN` from your shell without a default (the `migrate` service gets `DATABASE_URL` only). Docker Compose reads the
host's `ENV` variable too: if your shell sets `ENV` to something that is not `local`, `dev` or `prod`, the service stops at startup naming it.
