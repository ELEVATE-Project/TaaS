# Glossary

The glossary keeps corrections for words that a provider (Bhashini today) translates wrongly, in two ways: it is exported in the Bhashini
template format so the Bhashini team can add the terms, and, while they catch up, it can flag or correct the English output of a
translation (`options.glossary` of the translate call). Entries belong to a tenant; another tenant's entry answers 404, never 403.

Routes: `POST/GET /v1/glossary/entries`, `GET/PATCH/DELETE /v1/glossary/entries/{id}`, `GET /v1/glossary/export`,
`POST /v1/glossary/export/confirm`. Requests and responses for each are in the [API guide](api/index.md#glossary-endpoints).

## A worked example

The Bhashini model `bhashini/bodhan/Indic-trans-v4` translates the Kannada word ವ್ಯವಸಾಯ (farming) as "business".

1. Create an entry: English term `farming`, language `kn`, native term `ವ್ಯವಸಾಯ`, `wrong_english` `["business"]`, `also_ok` `["agriculture"]`. It starts as `draft`.
2. A person on your team checks it and moves it to `ready` with `PATCH {"status": "ready"}`.
3. Translate with `"options": {"glossary": "replace"}`. The source text contains ವ್ಯವಸಾಯ and the model's output contains "business", so
   "My father does business" becomes "My father does farming" and the item is marked `corrected: true`. With `"flag"` the text stays and the item is `needs_review`.
4. Export the `ready` entries (`GET /v1/glossary/export`), send the file to the Bhashini team and confirm the export. The entries become `sent`, and
   when Bhashini has added the term you mark them `accepted`.

## Entry status

```
draft  --> ready  --> sent  --> accepted
  ^  \      |  \       |
  |   \     v   \      v
  +----> rejected <----+
```

| From | Allowed moves |
|---|---|
| `draft` | `ready`, `rejected` |
| `ready` | `draft`, `rejected` |
| `sent` | `accepted`, `rejected` |
| `rejected` | `draft` |
| `accepted` | none (final) |

- A new entry is always `draft` (the API cannot create it in another status).
- `ready` means a person reviewed it. Only `ready`, `sent` and `accepted` entries act on translations; `draft` and
  `rejected` never do.
- `sent` is reached **only** by `POST /export/confirm`. A PATCH to `sent` is refused.
- `accepted` is reached **by hand** with `PATCH {"status": "accepted"}` from `sent`, when the Bhashini team says the term is in their
  glossary. It is final and stays harmless (it keeps acting on output until you decide otherwise).
- `sent_at` is set when an entry becomes `sent`. It is cleared when the entry leaves `sent` for `rejected` (a later `sent` is a new
  sending); it is kept for `accepted`.
- Term fields (`english_term`, `native_term`, `language`, `also_ok`, `wrong_english`) can be edited only while the entry is `draft` or
  `rejected`; `note` can always be edited. Sending the value an entry already has is not a change.

## When the API answers 409

| Case | Example |
|---|---|
| Duplicate | same tenant, language, English term (case ignored) and native term as an existing entry; the detail holds the id of the existing one. Also on PATCH. |
| Refused status move | any move not in the table above, for example `ready` to `accepted` or `accepted` to anything |
| Term edit on a reviewed entry | changing a term field of a `ready`, `sent` or `accepted` entry; move it back to `draft` first |
| Delete of a non-draft entry | only `draft` and `rejected` entries can be deleted |
| `sent` through PATCH | `sent` comes only from the export confirmation |

Bad values (empty or too long terms, control characters, lone surrogates and Unicode noncharacters, unknown language, `en` as a native
language, duplicated or overlapping `also_ok` and `wrong_english` words, more than 20 words) are 422. A `wrong_english` or `also_ok` word
must not contain the entry's own English term.

## Export and confirm

`GET /v1/glossary/export?format=xlsx|csv|json&status=ready` returns the Bhashini template (`Sheet1`, 23 header cells, one row per
English term; several native terms of one language in one term give extra rows that repeat the English term). `status` is `ready`
(default), `draft`, `sent`, `accepted` or `all` (all but `rejected`). The export id is in the `X-Export-Id` header and in the JSON form.

The export id is derived from the **content**: tenant, status filter, and the id and last update of every exported entry.

- Exporting unchanged entries again, in any format, gives the **same** id.
- An export with a different status filter, or after any entry was edited (anything, including its status or note), gives a **new** id, and
  the new id replaces the old one on those entries. The older id then answers 404 on confirm if no entry carries it any more.
- An entry edited after an export (any change except the note) loses its export id, so confirming the old export cannot mark changed
  content as sent. Only the latest content of an entry can be confirmed.
- `POST /export/confirm {"export_id": ...}` moves the entries that carry that id and are still `ready` to `sent`, and answers
  `{"export_id", "confirmed": n}`. Confirming again answers 200 with `confirmed: 0`. An unknown id is 404.

So the routine is: export, send the file to Bhashini, confirm promptly. Do not edit entries or export with another filter in between.

Exports and confirms lock the entries they touch in id order, and read them under the lock, so a change committed at the same moment is
either in the file (and the id) or clears the id afterwards. A file is limited to `GLOSSARY_EXPORT_MAX_ROWS` rows (422 asks for a narrower
status filter). Values that cannot be stored in a spreadsheet are replaced by U+FFFD; entries cannot contain them, so this only affects
rows that predate the rule. Cells that start with `=`, `+`, `-` or `@` are text in xlsx and get a leading quote in csv.

## How entries act on a translation

Only for `translate` and `transliterate-translate` (with `options.glossary` set and `target_language` `en`), only for entries of the calling tenant whose `language` is the request's source language and whose status is
`ready`, `sent` or `accepted`. On `transliterate-translate` the entries are matched against the native-script spelling that the translation was made
from (the `transliterated_text` of the result), not against the Latin letters you sent. Per item, entries are applied longest native term first; entries with the same native
term all look at the same source, in English-term order.

1. The entry applies when the source contains its native term (Unicode NFC, U+200C and U+200D ignored) starting at a word boundary; it may
   be followed by more letters (Indic suffixes). A stretch matched by a longer term is not matched again by a shorter one.
2. If the output already contains the English term or an `also_ok` word, nothing happens.
3. If it contains a `wrong_english` word: `replace` swaps it for the English term (at most as many times as the native term occurs in the
   source; status `ok`, `corrected: true`); `flag` leaves the text and returns `needs_review`.
4. Otherwise the item is `needs_review` and unchanged. An entry without `wrong_english` can only flag.

Words of `also_ok`, `wrong_english` and the English term are matched **as whole words, case-insensitively**, and phrases match across any
whitespace.

Known limits:

- Only a leading capital is kept: `Business` becomes `Farming`, and an all-caps `BUSINESS` also becomes `Farming`.
- A hyphen is a word boundary, so `business-class` becomes `farming-class`. Record a longer `wrong_english` phrase or a longer native
  term if that matters.
- It corrects only what was recorded; it does not find new mistakes.

Entries are cached per tenant for `GLOSSARY_CACHE_SECONDS`. A change made through this process shows at once; another process catches up
when its cache ends. The response `glossary.version` is `<latest update>-<8 hex of a hash of the entries in use>`, so it also changes when
an entry leaves the set. Large jobs (items times entries above 1000) run in a worker thread so they do not stop other requests.
