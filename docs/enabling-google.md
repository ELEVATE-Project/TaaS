# Enabling Google Translate later

Status: the Google adapter (`src/translation_service/providers/google.py`) is written and unit-tested against a fake client, so the
mechanism is in place. It has **not been called against the live Google API yet**. It is switched off by default
(`ALLOWED_PROVIDERS=bhashini`) and nothing else in the service depends on it. This page is the checklist for turning it on.

What Google can and cannot do here:
- Translation: yes (Cloud Translation, Advanced edition, v3, model `general/nmt`).
- Language detection: yes, once Google is enabled (model `language-detection/default`, `POST /v1/detect-language`). The code is tested against a fake
  client only, like the rest of the adapter, and detection is not stable with any provider: see
  [Providers and models](providers.md#language-detection). It is in the checks under "Open items" below.
- Romanized text in one call (`/v1/transliterate-translate`): no. It needs a provider that can transliterate, and Google cannot, so a request that
  names Google is refused with a 422. Use Bhashini for it.
- Transliteration: no. Cloud Translation has no call that turns one script into another; the v3 `transliteration_config` only lets
  Romanized input be translated. A request that wants Google translation and transliteration uses Bhashini (IndicXlit) for the
  transliteration: provider and model are chosen separately for the two tasks.
- Languages: the adapter maps the Indian languages Google lists for its NMT model. Bodo (`brx`), Santali (`sat`) and Kashmiri (`ks`)
  are left unmapped because no code was found for them; a request for them is refused with a 422.
- Privacy: the text you send to Google leaves India's public-sector stack. Decide whether that is acceptable for your data before you
  switch Google on, and leave it out of `ALLOWED_PROVIDERS` in any deployment where it is not.

## Steps

1. In Google Cloud: create (or pick) a project, enable billing, enable the **Cloud Translation API**.
2. Create a service account with the role **Cloud Translation API User**, create a JSON key, and store the key FILE outside the
   repository (never commit it; `.gitignore` already excludes `credentials/` and `*.json.key`).
3. Put these in the environment of the service (see `.env.example`):
   ```
   ALLOWED_PROVIDERS=bhashini,google
   GOOGLE_PROJECT_ID=<project id>
   GOOGLE_LOCATION=global
   GOOGLE_APPLICATION_CREDENTIALS=<path of the key file on the machine or in the container>
   ```
   With Docker Compose the key file needs a volume mount: [Configuration](configuration.md#google-cloud-translation) has the override example.
4. Start the service. It stops at startup, naming the variable, if the project id is empty or the key file is missing or unreadable.
   `GET /v1/providers` should now list `google` with its models and languages.
5. Verify with a handful of calls, never in bulk (set `ENABLE_COMPARE=true` for a side-by-side check against Bhashini):
   - translate one short text in each language you care about, `provider: "google"`, `model: "general/nmt"`;
   - check that every language you expect is accepted and that the quality is acceptable to your reviewers;
   - for any language Google refuses or gets wrong, do not send it to Google: use a Bhashini model for it.
6. Optional, later: a Google glossary resource built from the same glossary entries (needs a Cloud Storage bucket). Until then the
   service's own glossary (`options.glossary`) also corrects Google output.

## To turn it off again

Remove `google` from `ALLOWED_PROVIDERS`, and clear (or point at another provider) every default that names it
(`DEFAULT_TRANSLATION_*`, `DEFAULT_TRANSLITERATION_*`, `DEFAULT_DETECTION_*`) in the same change, then restart: the service refuses to start while a default names a provider that
is not allowed. It also refuses to start with an empty `ALLOWED_PROVIDERS`, so if `google` was the only provider, name another one first (for example
`bhashini`) and set the credentials it needs (`BHASHINI_TOKEN`) before the restart. Requests that name Google then get a 422 ("provider 'google' is not enabled").

## Open items that only a live check can close

- Which of the mapped language codes the live API really accepts for every pair (the adapter's list comes from Google's published
  language table, not from calls).
- That `language-detection/default` is accepted by the live API, what it returns for each language (including Indian languages written in Latin letters), and
  that `mni-Mtei` really comes back for Manipuri. Google detects one text per call, so a batch of many texts is many calls.
- Quotas and per-request limits of the project (the adapter sends at most 50 texts and 25,000 characters per request).
- Cost per million characters, and a monthly budget alert in Google Cloud.
