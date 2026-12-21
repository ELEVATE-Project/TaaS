# Providers and models

A **provider** is the company that does the language work. A **model** is one of its engines. TaaS puts one API in front of them: you
choose the provider and model for each request, and everything else (authentication, the glossary, limits, logging) works the same whichever you pick.

!!! warning "Language detection is not stable"
    If you plan to use `POST /v1/detect-language`, read [Language detection](#language-detection) first. The models disagree with each other, they
    are sometimes wrong with a high confidence, and no single answer is reliable enough to act on alone.

What each provider can do:

| Provider | State | Translate | Transliterate | Transliterate-translate | Detect language |
|---|---|---|---|---|---|
| `bhashini` | on by default | 3 models | 1 model | yes (one call, two tasks) | 3 models (not stable) |
| `google` | implemented, **switched off** | 1 model (`general/nmt`) | none | no (no transliteration) | 1 model (`language-detection/default`), fake-tested only |

*Transliterate-translate* is `POST /v1/transliterate-translate`: Romanized text is spelled in its own script and translated in one call. It needs
a provider that does both steps, which is why Google is not listed for it. *Detect language* is `POST /v1/detect-language`.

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
| `bhashini/indic-lang-detection-all` | language detection | not tied to a list | AI4Bharat. Not stable, see [measured results](#measured-on-real-answers) |
| `bhashini/iiiith/indic-lang-detection-all` | language detection | not tied to a list | IIIT Hyderabad. The first in the default list: the best in the [measured results](#measured-on-real-answers) |
| `bhashini/indic/tld` | language detection | not tied to a list | Its confidence mixes two scales; see [the models](#the-models) |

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
`BHASHINI_DETECTION_MODELS`, `GOOGLE_TRANSLATION_MODELS`, `GOOGLE_TRANSLITERATION_MODELS` and `GOOGLE_DETECTION_MODELS`. Removing a model from a list stops requests from using it. Adding a Bhashini translation or transliteration model needs a code
change as well: the service has to know which languages the model speaks, so it refuses to start when a listed Bhashini model has no language table.
Detection models have no language table.
See [Configuration](configuration.md#providers-and-defaults).

## Transliteration

Transliteration writes the same word in another script. It does not translate: `namaste` becomes `ನಮಸ್ತೆ`, and the Kannada place name ಮೈಸೂರು becomes `Mysuru`.

- The model is `ai4bharat/indicxlit--cpu-fsv2`. It accepts any pair of its 24 languages (including `en`), so you can also go from one Indic script to another.
- `target_language` defaults to `en`. To write Latin letters in an Indic script, set it: `"source_language": "en", "target_language": "kn"`.
- Typical uses are Romanized text that should be written in an Indic script, and names that should be written in Latin letters.
- Glossary options do not apply to transliteration.

## Transliterate and translate in one call

`POST /v1/transliterate-translate` takes Romanized text, an Indian language in Latin letters, spells it in the language's own script with a
transliteration model and translates the result with a translation model. Bhashini does both in **one pipeline call with two tasks**, using the
first spelling candidate for the translation. A request names three things together: `provider`, `model` (translation) and
`transliteration_model`. On invented Kannada, `nanage shikshaka aagabeku` became `ನನಗೆ ಶಿಕ್ಷಕ ಆಗಬೇಕು` and then `I want to be a teacher.`

- The transliteration model must be able to spell English letters in the language of the text (`en` to `kn`, for instance), and the translation
  model must support the pair `source_language` to `target_language`. A request that breaks either rule is refused with `422` before anything is sent.
- `source_language` is the language of the text (`kn`), never `en`.
- Google cannot serve it: it has no transliteration. The request is refused with `422`, and `GET /v1/providers` shows
  `transliterate_translate: false` for it. Use Bhashini.
- The glossary, if you switch it on, is matched against the native-script spelling. See
  [How it works](how-it-works.md#romanized-text-in-one-call).

## Language detection

!!! warning "Language detection is not stable"
    **No detection model is reliable enough to act on alone, and a high confidence does not prove an answer is right.** In our own tests on a
    handful of invented sentences, the three Bhashini models disagreed with each other, and several wrong answers came with a high confidence:

    - A **Hindi** sentence in Devanagari was detected correctly by the IIIT-H model. `bhashini/indic/tld` called it Bodo (`brx`) with 0.92, and the
      AI4Bharat model called it Maithili (`mai`) with 0.87.
    - **Romanized Kannada** was detected correctly only by the AI4Bharat model, with 1.0. `bhashini/indic/tld` said English with 1.0, and the IIIT-H
      model said English with 0.91.
    - A short **English** sentence was called Konkani (`kok`) by the AI4Bharat model, with 0.62.
    - The confidence scales differ between models.

    These were small checks on invented sentences. A larger measurement on real answers is under [Measured on real answers](#measured-on-real-answers):
    it confirms that the models are not interchangeable.

`POST /v1/detect-language` returns, for each text, up to `top_k` guesses, best first, each with a `language`, a `script` and a `confidence`
from 0 to 1. `top_k` is an upper limit: in practice each model gives **one** guess per text, so a `top_k` above 1 usually still returns one guess.
[How it works](how-it-works.md#language-detection) explains how the answer is normalised.

### Measured on real answers

In December 2026 we ran the three models on **289 real free-text survey answers** (60 in Kannada script, 60 in Devanagari, 9 in Gujarati or Odia
script, 100 English in Latin letters and 60 Indian-language answers written in Latin letters, "Romanized"). This is a small sample and the
labels are approximate: for native scripts the script decides the language (Devanagari counts as Hindi, or Marathi where the survey said so); for Latin
letters, a list of common English words, or of common Romanized Hindi and Kannada words, decides English or Romanized. Read the numbers as a guide, not as
a benchmark.

| What the text is | AI4Bharat | IIIT-H | `tld` |
|---|---|---|---|
| Kannada script (60): right language | 60 | 60 | 57 |
| Devanagari (60): right language | 50 | 59 | 45 |
| Gujarati or Odia script (9): right language | 9 | 9 | 9 |
| English in Latin letters (100): said `en` | 95 | 100 | 100 |
| Romanized Indian language (60): said English | 6 | 7 | 59 |
| Romanized Indian language (60): said `unknown` | 1 | **52** | 0 |
| Romanized Indian language (60): named an Indian language | 32 | 1 | 1 |
| Romanized Indian language (60): **the call failed** (HTTP 500) | 21 | 0 | 0 |

What this shows:

- **For text in a native script, the IIIT-H model was clearly the best.** The other two confuse Hindi with close languages: AI4Bharat said Maithili for
  7 Hindi answers, and `tld` said Bodo or Dogri for 14.
- **For text in Latin letters, IIIT-H separates English from everything else well:** it said `en` for all 100 English answers and `unknown` or `en` for
  59 of 60 Romanized ones, so `unknown` on Latin letters is a good sign that the text is Romanized and not English. `tld` calls almost everything in
  Latin letters English, **with confidence 1.0**, so it cannot tell Romanized text from English.
- **Naming the language of Romanized text is not solved.** Only the AI4Bharat model tries, and on a third of these texts the call failed with an HTTP 500
  (TaaS reports those items as failed, after its retries). When you know the language of the text from where it came from, such as the language of the
  form, send that as `source_language` instead of detecting it.
- **A high confidence does not make an answer right.** Wrong answers that came with a confidence of 0.9 or more: `tld` 62 of its 77 wrong answers,
  AI4Bharat 13 of 20, IIIT-H 2 of 8. An answer of `unknown`, and a failed call, are not counted as wrong in these figures.
- **`unknown` is an answer.** A model that does not know the language says `unknown` (the IIIT-H model does this often, sometimes with a high
  confidence). TaaS returns it as a guess with the language `unknown`, and does not treat it as a failure.

A suggested use, from these numbers: use IIIT-H, take the script from the letters, treat `unknown` and every low confidence as "check this", and never
accept a detected language of Romanized text without a person or another source.

### How to use it safely

1. **Treat low confidence as a reason to check.** A low confidence is a good sign that the guess is wrong. A high confidence is **not** a sign that
   it is right: the wrong answers above came with 0.87 to 1.0. Do not use a high-confidence threshold as a guarantee.
2. **Trust the script most.** `Latn` against `Knda` or `Deva` is the most dependable part of the answer, especially when it is read from the letters of
   the text, which is what TaaS does when the provider gives no script. It tells you that a text is in Latin letters, which is not yet
   enough to choose `/v1/transliterate-translate`: English also uses `Latn`, and that endpoint refuses `en` as the source. Use it only when you know,
   from somewhere other than the script (the form's language, for example), that the text is Romanized Kannada, Hindi or another Indian language. The weakest part is the **language inside Latin script**: Romanized Kannada, Hindi and
   English were mixed up by two of the three models.
3. **Do not rely on one model.** Run a second one on the texts that matter, and compare. A disagreement is a signal for a person to look.
4. **Send what matters, and what is uncertain, to a person.** Detection is good for sorting the easy texts, not for deciding the hard ones.
5. **Do not change your data on a guess alone.** Keep the original text, and record the model and the confidence beside the guess.

### The models

| Model id | From | Confidence | Notes |
|---|---|---|---|
| `bhashini/indic-lang-detection-all` | AI4Bharat | 0 to 1 (now and then a hair above 1, such as 1.00005, which TaaS clamps to 1.0) | Right on Kannada script; the only one that names a language for Romanized text, but it fails on many of those texts (HTTP 500); mixes Hindi with Maithili |
| `bhashini/iiiith/indic-lang-detection-all` | IIIT Hyderabad | 0 to 1 | The first in the default list. The best on native scripts and at telling English from other text in Latin letters in the measurement above. Often answers `unknown` for Romanized text |
| `bhashini/indic/tld` | Bhashini | **mixed**: 0.9997 for Kannada, but a literal `100.0` for English | TaaS reads a number above 1 as a percentage and divides it by 100. Said English, with 1.0, for Romanized Kannada, and Bodo for Devanagari Hindi |

Do not write code that assumes a model's scale: use the `confidence` TaaS returns, which is always between 0 and 1. Even so, the numbers of
different models are comparable in range, not in meaning.

Check any model on a sample of your own texts before you rely on it. Leave `DEFAULT_DETECTION_PROVIDER` and `DEFAULT_DETECTION_MODEL` empty,
as they are out of the box, if you want callers to choose deliberately each time.

### Google detection

Google offers the model `language-detection/default`. The code is **implemented and tested against a fake client only**: it has not been called
against the live Google service, like the rest of the Google adapter, and Google is switched off by default. Google does not tell the script, so TaaS
reads it from the letters. Google's `mni-Mtei` comes back as `mni`. Do not assume Google is more reliable than the Bhashini models: nothing has been
measured. See [Enabling Google](enabling-google.md).

## Google Cloud Translation

The Google adapter is implemented and tested against a fake client, but it has **not been verified against the live Google service** and
is switched off: `ALLOWED_PROVIDERS` is `bhashini` by default. While it is off, a request that names `google` gets `422` (`provider 'google' is not enabled`).

If you enable it, Google offers translation, with the model `general/nmt`, and [language detection](#google-detection), with `language-detection/default`. The translation covers `en` and these languages: `as`, `bn`, `doi`, `gom`, `gu`, `hi`,
`kn`, `mai`, `ml`, `mni`, `mr`, `ne`, `or`, `pa`, `sa`, `sd`, `si`, `ta`, `te`, `ur`. There is no Google transliteration (Cloud Translation has no such call): use
Bhashini for it, since provider and model are chosen separately for each request. Bodo, Santali and Kashmiri are not mapped. What you need and
how to switch it on is in [Enabling Google](enabling-google.md).

Texts sent to Google leave India's public-sector stack. Leave `google` out of `ALLOWED_PROVIDERS` in any deployment where that is not acceptable.

## Retries, batching and concurrency

- Texts go to a provider in batches, which run in parallel, at most `MAX_CONCURRENT_PROVIDER_CALLS` (default 8) calls to a provider at a time per process.
  The batch size is `BHASHINI_MAX_BATCH_SIZE` for Bhashini (default 10 texts per call) and `GOOGLE_MAX_BATCH_SIZE` for Google translation (default 50).
  Google detection sends one text per call whatever the setting.
- A call that fails with a server error, a timeout, a `408` or `429` from the provider, or a network error is retried up to the provider's retry setting
  (`BHASHINI_MAX_RETRIES` or `GOOGLE_MAX_RETRIES`, default 3), waiting `PROVIDER_RETRY_BACKOFF_SECONDS` (default 1 second, used for both) before the first
  retry and twice as long before each next one. The timeout of one call is `BHASHINI_TIMEOUT_SECONDS` or `GOOGLE_TIMEOUT_SECONDS` (default 60). Other
  errors are not retried.
- A batch that the provider rejects as a bad request is sent again text by text, so one bad text does not fail its neighbours.
- A provider failure that affects every item gives `502` (or `503` for an exhausted quota); otherwise failures are reported per item. See
  [Partial results](how-it-works.md#partial-results).
