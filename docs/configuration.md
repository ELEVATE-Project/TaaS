# Configuration

Every setting is an environment variable (or a line in a local `.env` file), read once at startup by `src/translation_service/config.py`
and checked as a whole. A wrong value stops the service with a message that names the variable. `.env.example` lists every variable with
its default; a test keeps that file, this page and `docker-compose.yml` in step with `config.py`.

Conventions:

- Lists are comma separated text (`bhashini,google`). Blanks around items are ignored, empty items are dropped, duplicates are removed.
- Booleans are `true` or `false`.
- **Secret** means the value must never be committed, logged or pasted into a ticket. Secrets are held as `SecretStr` and are never printed.
- "Required" means the service does not start without it.

## Service

| Variable | Default | Secret | Meaning |
|---|---|---|---|
| `ENV` | `local` | no | `local`, `dev` or `prod`. With `prod`, `LOG_PAYLOADS=true` is refused and `/docs`, `/redoc` and `/openapi.json` are not served. |
| `LOG_LEVEL` | `INFO` | no | `DEBUG`, `INFO`, `WARNING` or `ERROR`. |
| `LOG_FORMAT` | `json` | no | `json` (one object per line, for a log shipper) or `console` (readable, for a terminal). |
| `LOG_PAYLOADS` | `false` | no | Development only. Lets `text`, `texts`, `items` and `payload` fields into the logs, for debugging with synthetic data. Tokens, authorization headers and passwords stay hidden. Refused when `ENV=prod`. |

## Database

| Variable | Default | Secret | Meaning |
|---|---|---|---|
| `DATABASE_URL` | none, required | yes (holds the password) | Postgres with the asyncpg driver: `postgresql+asyncpg://user:password@host:5432/database`. Any other scheme is refused. |
| `DATABASE_POOL_MIN_SIZE` | `1` | no | Connections kept open. At least 1 and not above the maximum. |
| `DATABASE_POOL_MAX_SIZE` | `10` | no | Most connections the pool opens. At least 1. |

## Providers and defaults

| Variable | Default | Secret | Meaning |
|---|---|---|---|
| `ALLOWED_PROVIDERS` | `bhashini` | no | Providers this deployment may use: `bhashini`, `google`. At least one; an unknown name is refused. Each listed provider needs its credentials below. |
| `DEFAULT_TRANSLATION_PROVIDER` | empty | no | Provider used by `/v1/translate` when the request names none. Empty means the request must name provider and model. |
| `DEFAULT_TRANSLATION_MODEL` | empty | no | Model that goes with it. Set both or neither; the provider must be allowed and the model must be in its translation list. |
| `DEFAULT_TRANSLITERATION_PROVIDER` | empty | no | The same for `/v1/transliterate`. |
| `DEFAULT_TRANSLITERATION_MODEL` | empty | no | The same for `/v1/transliterate`. |

### Bhashini

| Variable | Default | Secret | Meaning |
|---|---|---|---|
| `BHASHINI_TOKEN` | empty | yes | Dhruva API token. Required when `bhashini` is in `ALLOWED_PROVIDERS`. |
| `BHASHINI_URL` | `https://dhruva-api.bhashini.gov.in/services/inference/pipeline` | no | Pipeline endpoint. Must be `https://`. |
| `BHASHINI_TIMEOUT_SECONDS` | `60.0` | no | Seconds to wait for one call. Greater than 0. |
| `BHASHINI_MAX_RETRIES` | `3` | no | Retries after a 5xx, 408, 429 or network error. `0` means none. |
| `BHASHINI_MAX_BATCH_SIZE` | `10` | no | Texts sent in one call. At least 1. |
| `BHASHINI_TRANSLATION_MODELS` | `bhashini/bodhan/Indic-trans-v4,ai4bharat/indictrans-v2-all-gpu--t4,bhashini/iiith/nmt-all` | no | Translation models a request may name. |
| `BHASHINI_TRANSLITERATION_MODELS` | `ai4bharat/indicxlit--cpu-fsv2` | no | Transliteration models a request may name. The two Bhashini lists must not both be empty. |

### Google Cloud Translation

Google is implemented but switched off by default and not verified against the real service. `docs/enabling-google.md` says what is needed.

| Variable | Default | Secret | Meaning |
|---|---|---|---|
| `GOOGLE_PROJECT_ID` | empty | no | Required when `google` is in `ALLOWED_PROVIDERS`. |
| `GOOGLE_LOCATION` | `global` | no | Translation location. Not empty. |
| `GOOGLE_APPLICATION_CREDENTIALS` | empty | the file is | Path of the service account key file (the path, never the content). Required when `google` is allowed, and the file must exist. |
| `GOOGLE_TRANSLATION_MODELS` | `general/nmt` | no | Translation models a request may name. |
| `GOOGLE_TRANSLITERATION_MODELS` | empty | no | Transliteration models a request may name; empty until one is confirmed. The two Google lists must not both be empty. |
| `GOOGLE_MAX_BATCH_SIZE` | `50` | no | Texts sent in one call. At least 1. |
| `GOOGLE_TIMEOUT_SECONDS` | `60.0` | no | Seconds to wait for one call. Greater than 0. |
| `GOOGLE_MAX_RETRIES` | `3` | no | Retries after a retryable error. `0` means none. |

With Docker, the key file must exist inside the container, so the path is a path in the container and the file has to be mounted. Put the
key in `credentials/` (ignored by git and by the image build) and add a `docker-compose.override.yml`:

```yaml
services:
  app:
    volumes:
      - ./credentials/google-key.json:/run/secrets/google-key.json:ro
```

with `ALLOWED_PROVIDERS=bhashini,google`, `GOOGLE_PROJECT_ID=...` and `GOOGLE_APPLICATION_CREDENTIALS=/run/secrets/google-key.json`. The
container runs as uid 10001, so the file must be readable by that user.

## Limits

| Variable | Default | Secret | Meaning |
|---|---|---|---|
| `MAX_ITEMS_PER_REQUEST` | `200` | no | Most items in one request. At least 1. |
| `MAX_TEXT_CHARS` | `5000` | no | Longest text. A longer one fails as an item (`bad_request`) without a provider call. |
| `MAX_REQUEST_BYTES` | `8388608` | no | Largest body (8 MiB; 200 items of 5000 characters of Indic text is about 3 MB). A larger one gets 413 on every path (a client that escapes non-ASCII characters in its JSON, such as Python's `json.dumps` default, sends 6 bytes for every Indic character, so a full batch of 200 x 5000 characters is about 6 MB), judged by `Content-Length` and by the bytes actually read. |
| `MAX_CONCURRENT_PROVIDER_CALLS` | `8` | no | Provider calls in flight at once, per process. |
| `REQUEST_TIMEOUT_SECONDS` | `120.0` | no | Seconds a whole request may take. Greater than 0, and not below `BHASHINI_TIMEOUT_SECONDS` or `GOOGLE_TIMEOUT_SECONDS`. |
| `RATE_LIMIT_PER_MINUTE` | `0` | no | Requests per minute per calling service (a fixed one-minute window; 429 with `Retry-After` above it). `0` means off. The count is kept in the memory of each process, so with several workers or containers the effective limit is this number times the number of processes. It is counted per calling service (by service id) after authentication succeeds, so nothing the caller chooses becomes a key. Requests whose `Authorization` header is not `Bearer svc_<token>` share one extra window of 10 times this number per minute. `/health` and `/ready` are never limited. |
| `PROVIDER_RETRY_BACKOFF_SECONDS` | `1.0` | no | Wait before the first retry of a provider call; it grows with each retry. `0` means no wait. |

## Compare (quality checks)

| Variable | Default | Secret | Meaning |
|---|---|---|---|
| `ENABLE_COMPARE` | `false` | no | Switches `/v1/compare` on. |
| `COMPARE_MAX_ITEMS` | `20` | no | Most items in one compare request. At least 1. |
| `COMPARE_MAX_TARGETS` | `4` | no | Most provider and model targets in one compare request. At least 1. |

## Request log

| Variable | Default | Secret | Meaning |
|---|---|---|---|
| `REQUEST_LOG_DB` | `true` | no | Write one row of metadata (never text) per call that got past authentication to `request_log` (requests rejected earlier, with 400, 401, 403, 413 or 429, have none). The write is cut off after 2 seconds. Without it `GET /v1/requests/{request_id}` finds nothing; the log lines are written either way. |
| `REQUEST_LOG_RETENTION_DAYS` | `90` | no | Days to keep rows. `translation-service purge-request-log` deletes older ones (that command reads only this and `DATABASE_URL`). At least 1. |

## Glossary

| Variable | Default | Secret | Meaning |
|---|---|---|---|
| `GLOSSARY_MAX_TERM_CHARS` | `100` | no | Longest glossary term. At least 1. |
| `GLOSSARY_EXPORT_MAX_ROWS` | `5000` | no | Most rows in one export. At least 1. |
| `GLOSSARY_CACHE_SECONDS` | `60` | no | Seconds that applied entries are cached; a change shows up in the output after at most this long. `0` means no cache. |

## Variables that are not settings

`docker-compose.yml` also reads `POSTGRES_USER`, `POSTGRES_PASSWORD`, `POSTGRES_DB` (all `taas` by default), `POSTGRES_HOST_PORT`
(`5433`) and `PORT` (`8000`) from the host environment. They configure the compose stack, not the service. The compose file builds
`DATABASE_URL` from the `POSTGRES_*` values and takes `BHASHINI_TOKEN` from your shell without a default (the `migrate` service gets `DATABASE_URL` only). Docker Compose reads the
host's `ENV` variable too: if your shell sets `ENV` to something that is not `local`, `dev` or `prod`, the service stops at startup naming it.
