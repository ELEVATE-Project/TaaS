# Getting started

This page takes you from a fresh checkout to a first translation in about five minutes. You need:

- Docker with Docker Compose (or, for the second route, Python 3.10 or newer and a Postgres database);
- a Bhashini (Dhruva) API token. TaaS does not work without one: it is the credential TaaS uses to call Bhashini. Treat it as a secret.

## Start the service with Docker Compose

The repository's `docker-compose.yml` builds the image from source and starts three things: a Postgres database, a one-shot job that creates
the tables, and the service itself.

```bash
git clone https://github.com/ELEVATE-Project/TaaS.git
cd TaaS
export BHASHINI_TOKEN=<your-bhashini-token>
docker compose up --build
```

`docker compose` refuses to start when `BHASHINI_TOKEN` is not set, so every compose command (including the ones below) needs it in your
shell. The service listens on port 8000 (set `PORT` to change it). In a second terminal, check that it is up:

```bash
curl -s http://localhost:8000/health
curl -s http://localhost:8000/ready
```

```json
{"status":"ok","version":"0.1.0"}
{"status":"ready","checks":{"database":"ok","providers":["bhashini"]}}
```

`/health` says the process is running. `/ready` also says that the database answers and that a provider is configured.

## Create a tenant and a calling service

Callers do not sign up through the API. Someone with access to the database creates a **tenant** (the programme the texts belong to) and a
**calling service** (the system that will call TaaS), and gets a token for the service. The `admin` helper in the compose file does this:

```bash
docker compose --profile tools run --rm admin create-tenant --id demo --name "Demo programme"
docker compose --profile tools run --rm admin create-service --name survey-analysis --tenant demo
```

```text
created tenant demo
created service survey-analysis (id ca8d308b-5ba8-459c-8757-f5392c6a1c0d) for tenants: demo
token: svc_pYUSYIsQFFwglvA_Afe4icZzPtg4mBfzaO4LsWOwRMM
WARNING: This token is shown only once and cannot be shown again. Store it now; only its hash is kept.
```

(Docker Compose may print a few status lines of its own before these.) Copy the token now. Only a hash of it is stored, so it cannot be shown again (you can issue a new one with `rotate-token`, see the
[runbook](runbook.md#rotate-a-token)). The token in this example is made up. Tenant ids are lower-case slugs: 1 to 50 characters from `a-z`, `0-9`, `_` and `-`.

## Make your first call

Every call under `/v1` carries two headers: `Authorization: Bearer <token>` names the calling service and `X-Tenant-Id` names the tenant it
acts for.

```bash
export TAAS=http://localhost:8000
export TOKEN=<your-token>
```

What does this deployment offer? List providers, models, languages and limits:

```bash
curl -s $TAAS/v1/providers \
  -H "Authorization: Bearer $TOKEN" -H "X-Tenant-Id: demo"
```

Translate a Hindi sentence ("I like to study") to English:

```bash
curl -s $TAAS/v1/translate \
  -H "Authorization: Bearer $TOKEN" -H "X-Tenant-Id: demo" \
  -H "Content-Type: application/json" \
  -d '{
    "provider": "bhashini",
    "model": "bhashini/bodhan/Indic-trans-v4",
    "source_language": "hi",
    "target_language": "en",
    "items": [{"id": "answer-1", "text": "मुझे पढ़ना पसंद है"}]
  }'
```

```json
{
  "request_id": "req_01MA7MX34TD5BWMDF3B6D9PNPT",
  "provider": "bhashini",
  "model": "bhashini/bodhan/Indic-trans-v4",
  "source_language": "hi",
  "target_language": "en",
  "results": [
    {"id": "answer-1", "status": "ok", "text": "I like to study", "corrected": false, "glossary": []}
  ],
  "usage": {"items": 1, "chars": 18, "failed": 0},
  "glossary": {"applied": 0, "flagged": 0}
}
```

(The response is shown indented; the service sends it on one line. The `text` is whatever the Bhashini model returns, so your wording may differ.
The fields are always these.)

Transliterate a word, writing the Latin letters `namaste` in Kannada script:

```bash
curl -s $TAAS/v1/transliterate \
  -H "Authorization: Bearer $TOKEN" -H "X-Tenant-Id: demo" \
  -H "Content-Type: application/json" \
  -d '{
    "provider": "bhashini",
    "model": "ai4bharat/indicxlit--cpu-fsv2",
    "source_language": "en",
    "target_language": "kn",
    "items": [{"id": "w1", "text": "namaste"}]
  }'
```

The result has the same shape; its `text` is `ನಮಸ್ತೆ`.

Two more calls exist: [`/v1/transliterate-translate`](api/index.md#post-v1transliterate-translate) for Romanized text, and
[`/v1/detect-language`](api/index.md#post-v1detect-language) to guess a language. Detection is only a guess; read its warning before you use it.

If a call fails, the answer is `{"detail": "..."}` with an HTTP status. The [API guide](api/index.md#errors) lists every one.

## Try the glossary

Bhashini's `bhashini/bodhan/Indic-trans-v4` model translates the Kannada word ವ್ಯವಸಾಯ (farming) as "business". Record the correction, mark it
reviewed, and ask for it to be applied:

```bash
curl -s $TAAS/v1/glossary/entries \
  -H "Authorization: Bearer $TOKEN" -H "X-Tenant-Id: demo" -H "Content-Type: application/json" \
  -d '{"english_term": "farming", "language": "kn", "native_term": "ವ್ಯವಸಾಯ",
       "also_ok": ["agriculture"], "wrong_english": ["business"]}'
```

The answer holds the new entry, with an `id` and `"status": "draft"`. A draft never changes a translation. Move it to `ready` (use the `id`
from the answer):

```bash
curl -s -X PATCH $TAAS/v1/glossary/entries/<entry-id> \
  -H "Authorization: Bearer $TOKEN" -H "X-Tenant-Id: demo" -H "Content-Type: application/json" \
  -d '{"status": "ready"}'
```

Now translate with `"options": {"glossary": "replace"}`:

```bash
curl -s $TAAS/v1/translate \
  -H "Authorization: Bearer $TOKEN" -H "X-Tenant-Id: demo" -H "Content-Type: application/json" \
  -d '{
    "provider": "bhashini",
    "model": "bhashini/bodhan/Indic-trans-v4",
    "source_language": "kn",
    "items": [{"id": "a1", "text": "ನನ್ನ ತಂದೆ ವ್ಯವಸಾಯ ಮಾಡುತ್ತಾರೆ"}],
    "options": {"glossary": "replace"}
  }'
```

When the model says "My father does business", the item in the answer is corrected:

```json
{
  "id": "a1",
  "status": "ok",
  "text": "My father does farming",
  "corrected": true,
  "glossary": [
    {"entry_id": "46d2369c-5ca0-405a-b7b7-afa63523c348", "term": "farming", "action": "replaced", "from": "business", "to": "farming"}
  ]
}
```

With `"glossary": "flag"` the text is left alone and the item gets `"status": "needs_review"` instead. The [glossary page](glossary.md) has the
rules.

## Run without Docker Compose

You need Python 3.10 or newer and a Postgres database. The compose file can give you the database: `docker compose up -d db` publishes it on
`127.0.0.1:5433`, which is what `.env.example` expects.

```bash
git clone https://github.com/ELEVATE-Project/TaaS.git
cd TaaS
python -m venv .venv && . .venv/bin/activate
pip install -e .
cp .env.example .env                     # then put your Bhashini token into BHASHINI_TOKEN
alembic upgrade head                     # creates the tables
uvicorn translation_service.main:create_app --factory --host 0.0.0.0 --port 8000
```

The service, `alembic` and the helper scripts read `.env` in the working directory (a variable in the environment wins over the file). Create
tenants and services with `python scripts/add_service.py create-tenant --id demo --name "Demo programme"` and `python scripts/add_service.py
create-service --name survey-analysis --tenant demo`.

## Build the image yourself

TaaS is not published as a ready-made image. Build one from the repository:

```bash
docker build -t taas .
```

The image does not contain a database and does not run the migration. Run both against a Postgres you provide. The host in `DATABASE_URL`
must be reachable from inside the container, so `localhost` (the default of `.env.example`) is not right there:

```bash
docker run --rm -e DATABASE_URL=<your-database-url> taas alembic upgrade head
docker run -d -p 8000:8000 --env-file .env -e DATABASE_URL=<your-database-url> taas
```

Pass the same `DATABASE_URL` to both commands: the second one reads `.env`, whose `DATABASE_URL` points at `localhost`, which inside the
container is the container itself. (A `-e` on the command line wins over the file.) Or change `DATABASE_URL` in `.env` first.

## Next

- [How it works](how-it-works.md): the ideas behind tenants, tasks, items and the glossary.
- [Configuration](configuration.md): every setting, starting with the ones you are most likely to change.
- [API guide](api/index.md): every endpoint with a request and a response.
