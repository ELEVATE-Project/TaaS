# Providers and models

A **provider** is the company that does the language work. A **model** is one of its engines. TaaS puts one API in front of them: you
choose the provider and model for each request, and everything else (authentication, the glossary, limits, logging) works the same whichever you pick.

| Provider | State | Translation | Transliteration |
|---|---|---|---|
| `bhashini` | on by default | 3 models | 1 model |
| `google` | implemented, **switched off** | 1 model (`general/nmt`) | none |

## Bhashini

[Bhashini](https://bhashini.gov.in/) is India's public language-technology platform. TaaS calls its Dhruva pipeline API with an API token that the
operator supplies in `BHASHINI_TOKEN`. The token is a secret: it is sent only to Bhashini and never appears in a response, a log or the database.

### Models

| Model id | Task | Languages | Notes |
|---|---|---|---|
| `bhashini/bodhan/Indic-trans-v4` | translation | 19 (listed below) | An IndicTrans2 deployment |
| `ai4bharat/indictrans-v2-all-gpu--t4` | translation | the same 19 | IndicTrans2 on a GPU |
| `bhashini/iiith/nmt-all` | translation | 30, including Punjabi, Urdu and several regional languages | IIIT Hyderabad |
| `ai4bharat/indicxlit--cpu-fsv2` | transliteration | 24 | IndicXlit |

A model translates between any two of its languages, in either direction (`en` to `kn`, `kn` to `en`, `hi` to `kn`). A pair is refused with
`422` when one of the codes is not in the model's list, or when source and target are the same.

### Languages

| Code | Language | Indic-trans-v4 | indictrans-v2 | nmt-all | indicxlit |
|---|---|:-:|:-:|:-:|:-:|
| `en` | English | yes | yes | yes | yes |
| `as` | Assamese | yes | yes | yes | yes |
| `awa` | Awadhi | no | no | yes | no |
| `bn` | Bengali | yes | yes | yes | yes |
| `bho` | Bhojpuri | no | no | yes | no |
| `brx` | Bodo | no | no | yes | yes |
| `bra` | Braj | no | no | yes | no |
| `doi` | Dogri | yes | yes | yes | yes |
| `gu` | Gujarati | yes | yes | yes | yes |
| `hi` | Hindi | yes | yes | yes | yes |
| `kn` | Kannada | yes | yes | yes | yes |
| `ks` | Kashmiri | yes | yes | yes | yes |
| `kha` | Khasi | no | no | yes | no |
| `gom` | Konkani | yes | yes | yes | yes |
| `mag` | Magahi | no | no | yes | no |
| `mai` | Maithili | no | no | yes | yes |
| `ml` | Malayalam | yes | yes | yes | yes |
| `mni` | Manipuri (Meitei) | yes | yes | yes | yes |
| `mr` | Marathi | yes | yes | yes | yes |
| `lus` | Mizo | no | no | yes | no |
| `ne` | Nepali | yes | yes | yes | yes |
| `or` | Odia | yes | yes | yes | yes |
| `pa` | Punjabi | no | no | yes | yes |
| `sa` | Sanskrit | yes | yes | yes | yes |
| `sat` | Santali | yes | yes | yes | yes |
| `sd` | Sindhi | yes | yes | yes | yes |
| `si` | Sinhala | no | no | no | yes |
| `ta` | Tamil | yes | yes | yes | yes |
| `te` | Telugu | yes | yes | yes | yes |
| `tu` | Tulu | no | no | yes | no |
| `ur` | Urdu | no | no | yes | yes |

The codes are the ones you send as `source_language` and `target_language`. The lists above are the ones built into this version of
TaaS; `GET /v1/providers` returns the same lists for the deployment you are calling, so a client can read them instead of hard-coding them.

## Choosing a provider and model for a request

Put both in the request body:

```json
{"provider": "bhashini", "model": "bhashini/iiith/nmt-all", "source_language": "pa", "items": [{"id": "1", "text": "..."}]}
```

- Both fields come together. Leave both out to use the deployment's default for that task. The operator sets defaults with
  `DEFAULT_TRANSLATION_PROVIDER` and `DEFAULT_TRANSLATION_MODEL` (and the two `DEFAULT_TRANSLITERATION_*` settings). Out of the box there are
  **no defaults**, and a request without provider and model is refused with `422`. `GET /v1/providers` shows the defaults that are set.
- A provider that is not enabled in the deployment, or a model that is not on its allow-list for the task, is refused with `422` before anything is sent.
- TaaS never falls back to another provider by itself. If a provider is down, repeat the request with another one.

How to pick a model:

1. **Check the language.** For translation, only `bhashini/iiith/nmt-all` covers Punjabi, Urdu, Maithili, Bodo and the regional languages in the table above; the
   two IndicTrans2 models do not.
2. **Compare on your own texts.** Models disagree. The Kannada word ವ್ಯವಸಾಯ (farming) is translated as "business" by
   `bhashini/bodhan/Indic-trans-v4` and as "farming" by the other two. If the operator has enabled it, [`POST /v1/compare`](api/index.md#post-v1compare)
   runs the same texts through several models side by side.
3. **Cover the remaining mistakes with the glossary.** A model that is good overall can still get a few words wrong. Record those once and
   they are flagged or fixed in later translations. See [Glossary](glossary.md).

### What the operator can change

The models a request may name are an allow-list in the settings: `BHASHINI_TRANSLATION_MODELS`, `BHASHINI_TRANSLITERATION_MODELS`,
`GOOGLE_TRANSLATION_MODELS` and `GOOGLE_TRANSLITERATION_MODELS`. Removing a model from a list stops requests from using it. Adding a Bhashini model needs a code
change as well: the service has to know which languages the model speaks, so it refuses to start when a listed Bhashini model has no language table.
See [Configuration](configuration.md#providers-and-defaults).

## Transliteration

Transliteration writes the same word in another script. It does not translate: `namaste` becomes `ನಮಸ್ತೆ`, and the Kannada place name ಮೈಸೂರು becomes `Mysuru`.

- The model is `ai4bharat/indicxlit--cpu-fsv2`. It accepts any pair of its 24 languages (including `en`), so you can also go from one Indic script to another.
- `target_language` defaults to `en`. To write Latin letters in an Indic script, set it: `"source_language": "en", "target_language": "kn"`.
- Typical uses are Romanized text that should be written in an Indic script, and names that should be written in Latin letters.
- Glossary options do not apply to transliteration.

## Google Cloud Translation

The Google adapter is implemented and tested against a fake client, but it has **not been verified against the live Google service** and
is switched off: `ALLOWED_PROVIDERS` is `bhashini` by default. While it is off, a request that names `google` gets `422` (`provider 'google' is not enabled`).

If you enable it, Google offers translation only, with the model `general/nmt`, for `en` and these languages: `as`, `bn`, `doi`, `gom`, `gu`, `hi`,
`kn`, `mai`, `ml`, `mni`, `mr`, `ne`, `or`, `pa`, `sa`, `sd`, `si`, `ta`, `te`, `ur`. There is no Google transliteration (Cloud Translation has no such call): use
Bhashini for it, since provider and model are chosen separately for each request. Bodo, Santali and Kashmiri are not mapped. What you need and
how to switch it on is in [Enabling Google](enabling-google.md).

Texts sent to Google leave India's public-sector stack. Leave `google` out of `ALLOWED_PROVIDERS` in any deployment where that is not acceptable.

## Retries, batching and concurrency

- Texts go to a provider in batches (`BHASHINI_MAX_BATCH_SIZE`, default 10, texts per call). Batches run in parallel, at most `MAX_CONCURRENT_PROVIDER_CALLS` (default 8) calls to a provider at a time per process.
- A call that fails with a server error, a timeout (`BHASHINI_TIMEOUT_SECONDS`), a `408` or `429` from the provider, or a network error is retried up to
  `BHASHINI_MAX_RETRIES` times (default 3), waiting `PROVIDER_RETRY_BACKOFF_SECONDS` (default 1 second) before the first retry and twice as long before each
  next one. Other errors are not retried.
- A batch that the provider rejects as a bad request is sent again text by text, so one bad text does not fail its neighbours.
- A provider failure that affects every item gives `502` (or `503` for an exhausted quota); otherwise failures are reported per item. See
  [Partial results](how-it-works.md#partial-results).
