# TaaS: Translation as a Service

<div class="taas-hero" markdown>
![ELEVATE - Education Leadership Platform by ShikshaLokam](assets/elevate-logo.png)
</div>

TaaS is a small HTTP service that translates and transliterates short texts between Indian languages and English, translates Romanized text in
one call, and guesses the language of a text. It sends the texts to [Bhashini](https://bhashini.gov.in/) and returns one result per text. A Google Cloud Translation adapter is also implemented, but it is switched
off by default.

Programmes that collect free-text answers in many languages (surveys, feedback forms, interviews) need those answers in one language before
anyone can analyse them. A data-analysis service sends the texts to TaaS and gets English back.

[Get started](getting-started.md){ .md-button .md-button--primary }
[API reference](api/reference.md){ .md-button }

## What it does

- **Translates** from an Indian language to English, or between other supported pairs, with the Bhashini model you choose for each request.
- **Transliterates**: writes a word in another script without translating it (`namaste` to `ನಮಸ್ತೆ`, or a Kannada place name to Latin letters).
- **Translates Romanized text in one call.** An Indian language written in Latin letters (`nanage shikshaka aagabeku`) is spelled in its own script
  (`ನನಗೆ ಶಿಕ್ಷಕ ಆಗಬೇಕು`) and translated (`I want to be a teacher.`) by one provider call. The answer has both.
- **Guesses the language of a text.** `POST /v1/detect-language` returns up to five guesses with a script and a confidence.
  **Caution: detection is not stable.** The models disagree with each other and can be wrong with a high confidence, so do not act on one answer alone. See the
  [warning in the API guide](api/index.md#post-v1detect-language).
- **Reports partial results.** A request with 200 texts is answered with 200 results. If one text is too long or is refused by the provider,
  that item is marked `failed` and the other 199 are still returned.
- **Corrects known mistakes with a glossary.** If a model is known to translate a word wrongly (for example it translates the Kannada word for
  farming as "business"), you record the correction once. TaaS can then flag or fix that word in every later translation, and exports the
  corrections in the Bhashini glossary template so the Bhashini team can fix the model itself.
- **Separates callers.** Each calling service has its own token and can act only for the tenants (programmes) it has been granted. Glossaries
  and request records belong to a tenant.
- **Makes every call traceable.** Each response has a request id; each call writes one summary log line, and, for an authenticated call while
  `REQUEST_LOG_DB` is on (the default), one metadata record. Calls such as `/health`, and every call when `REQUEST_LOG_DB=false`, leave no record. You
  can attach your own trace id.
- **Does not keep your texts.** Request and response texts are never written to the database or to the logs.

## How a call flows

```
  calling service  --HTTPS-->  TaaS (FastAPI)  --+--> Bhashini
  (token + tenant)               |               +--> Google (off by default)
                                 +--> Postgres: tenants, tokens, glossary, request log
```

## Where to go next

| You want to | Read |
|---|---|
| Run the service and make a first call | [Getting started](getting-started.md) |
| Understand tenants, tasks, items, partial results and the glossary | [How it works](how-it-works.md) |
| See every endpoint with examples, and every error | [API guide](api/index.md) and the [API reference](api/reference.md) |
| Know which models and languages exist and how to pick one | [Providers and models](providers.md) |
| Change a setting | [Configuration](configuration.md) |
| Add, review and export glossary corrections | [Glossary](glossary.md) |
| Operate it: migrations, tokens, logs, a provider outage | [Runbook](runbook.md) |
| Turn on Google Translate | [Enabling Google](enabling-google.md) |

## Project

TaaS is open source under the MIT licence and is built by ELEVATE, the Education Leadership Platform by ShikshaLokam. The code and the issue
tracker are in the [GitHub repository](https://github.com/ELEVATE-Project/TaaS).
