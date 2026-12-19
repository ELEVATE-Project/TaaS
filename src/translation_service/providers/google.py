"""
Google Cloud Translation (Advanced, v3) provider, through the official async client and a service account key file.

Translation uses `translate_text` with an explicit model path (`projects/P/locations/L/models/general/nmt`).

Transliteration is NOT available: Cloud Translation has no standalone transliteration call (the v3 `transliteration_config` only lets
Romanized source text be translated). `models(TRANSLITERATE)` therefore returns whatever the operator configured (empty by default),
`supports(TRANSLITERATE, ...)` is always False and `transliterate()` refuses without calling Google. A caller that wants transliteration
asks another provider (Bhashini, IndicXlit); translation and transliteration providers are chosen separately.

Failure handling: the library's own retry is switched off (`retry=None`) so that the attempts and the backoff are this adapter's and
are countable. Throttling, 5xx, timeouts and network errors are retried with exponential backoff; rejected input and rejected
credentials are not. Error messages carry the exception CLASS name only, never its text, which can echo the request.
"""
from __future__ import annotations

import asyncio
import inspect
import logging
from collections.abc import Sequence

from google.api_core import exceptions as gexc
from google.auth import exceptions as auth_exc
from google.cloud import translate_v3
from google.oauth2 import service_account

from translation_service.config import Settings
from translation_service.errors import ERROR_AUTH, ERROR_BAD_REQUEST, ERROR_QUOTA, ERROR_SERVICE
from translation_service.providers.base import ProviderError, Task

log = logging.getLogger(__name__)

CLOUD_PLATFORM_SCOPE = "https://www.googleapis.com/auth/cloud-platform"

# Google allows 30,000 code points per request; stay below it. Python's len() counts code points.
MAX_CHARS_PER_CALL = 25_000

# API code -> Google code. Checked against https://cloud.google.com/translate/docs/languages (NMT column) on 2026-12-16.
# Bodo (brx), Santali (sat) and Kashmiri (ks) are deliberately absent: Google lists no code for them.
GOOGLE_LANGUAGE_CODES: dict[str, str] = {
    "en": "en",
    "kn": "kn", "hi": "hi", "mr": "mr", "te": "te", "or": "or", "ta": "ta", "gu": "gu", "pa": "pa", "ml": "ml", "bn": "bn",
    "as": "as", "ne": "ne", "sa": "sa", "sd": "sd", "ur": "ur", "si": "si",
    "gom": "gom", "mai": "mai", "doi": "doi",
    "mni": "mni-Mtei",
}

# What is worth another attempt: throttling, server side failures, timeouts, an interrupted network.
_RETRYABLE = (
    gexc.ResourceExhausted,
    gexc.TooManyRequests,
    gexc.ServerError,        # 500, 501, 503, 504, Unknown, DataLoss; DeadlineExceeded is a GatewayTimeout
    gexc.DeadlineExceeded,
    gexc.Aborted,
    gexc.RetryError,
    auth_exc.TransportError,  # fetching the access token failed on the network
    OSError,                 # ConnectionError, TimeoutError
)
_QUOTA = (gexc.ResourceExhausted, gexc.TooManyRequests)
# A request that Google (or the proto builder: UnicodeEncodeError is a ValueError) refuses because of its content. NotFound is NOT here:
# it means the project, location or model path is wrong, which is configuration; core would retry text by text for nothing.
_BAD_REQUEST = (gexc.InvalidArgument, gexc.FailedPrecondition, ValueError)
_AUTH = (gexc.PermissionDenied, gexc.Unauthenticated, auth_exc.RefreshError)

_backoff_sleep = asyncio.sleep  # a module attribute so that tests can replace it


def _is_retryable(exc: BaseException) -> bool:
    """google-auth marks a transient token-endpoint failure (`retryable`) on a RefreshError that is otherwise a rejected credential."""
    if isinstance(exc, auth_exc.RefreshError):
        return getattr(exc, "retryable", False) is True
    return isinstance(exc, _RETRYABLE)


def _failure_kind(exc: BaseException) -> str:
    """The ProviderError kind of a failure that is final (no attempts left, or never retried)."""
    if isinstance(exc, auth_exc.RefreshError) and _is_retryable(exc):
        return ERROR_SERVICE        # the credentials were not judged, the token endpoint was unreachable
    if isinstance(exc, _AUTH):
        return ERROR_AUTH
    if isinstance(exc, _BAD_REQUEST):
        return ERROR_BAD_REQUEST
    if isinstance(exc, _QUOTA):
        return ERROR_QUOTA
    return ERROR_SERVICE


def split_batches(texts: Sequence[str], max_items: int, max_chars: int = MAX_CHARS_PER_CALL) -> list[list[str]]:
    """
    Consecutive batches of at most `max_items` texts and `max_chars` characters, in input order.

    A text longer than `max_chars` gets a batch of its own: the API's MAX_TEXT_CHARS stops that earlier, and Google answers
    bad_request if it ever happens.
    """
    batches: list[list[str]] = []
    current: list[str] = []
    current_chars = 0
    for text in texts:
        if len(current) > 0 and (len(current) >= max_items or current_chars + len(text) > max_chars):
            batches.append(current)
            current, current_chars = [], 0
        current.append(text)
        current_chars += len(text)
    if len(current) > 0:
        batches.append(current)
    return batches


class GoogleProvider:
    """Provider on Cloud Translation v3. Safe for concurrent use: it holds no per-request state."""

    name = "google"

    def __init__(self, settings: Settings, *, client: translate_v3.TranslationServiceAsyncClient | None = None):
        project = settings.GOOGLE_PROJECT_ID.strip()
        location = settings.GOOGLE_LOCATION.strip()
        if len(project) == 0:
            raise ValueError("GOOGLE_PROJECT_ID is required for the Google provider")
        if len(location) == 0:
            raise ValueError("GOOGLE_LOCATION is required for the Google provider")
        self._project = project
        self._location = location
        self._parent = f"projects/{project}/locations/{location}"
        self._translation_models = settings.google_translation_models
        self._transliteration_models = settings.google_transliteration_models
        self._max_batch_size = settings.GOOGLE_MAX_BATCH_SIZE
        self._timeout = settings.GOOGLE_TIMEOUT_SECONDS
        self._max_retries = settings.GOOGLE_MAX_RETRIES
        self._backoff = settings.PROVIDER_RETRY_BACKOFF_SECONDS
        self._client = client if client is not None else self._build_client(settings.GOOGLE_APPLICATION_CREDENTIALS.strip())

    def __repr__(self) -> str:
        return f"GoogleProvider(project={self._project!r}, location={self._location!r})"

    @staticmethod
    def _build_client(key_path: str) -> translate_v3.TranslationServiceAsyncClient:
        """Load the key at construction so a missing or broken file stops the service at startup, not on the first request."""
        if len(key_path) == 0:
            raise ValueError("GOOGLE_APPLICATION_CREDENTIALS (the path of the service account key file) is required")
        try:
            credentials = service_account.Credentials.from_service_account_file(key_path, scopes=[CLOUD_PLATFORM_SCOPE])
        except (OSError, ValueError, auth_exc.GoogleAuthError) as exc:
            # The exception text can quote file content: report the class only.
            raise ProviderError(f"Google credentials file could not be loaded ({type(exc).__name__})", ERROR_AUTH) from None
        return translate_v3.TranslationServiceAsyncClient(credentials=credentials)

    # ------------------------------------------------------------------ interface
    def models(self, task: Task) -> tuple[str, ...]:
        return self._translation_models if task is Task.TRANSLATE else self._transliteration_models

    @property
    def batch_size(self) -> int:
        """Texts per Google call (the adapter splits larger requests itself)."""
        return self._max_batch_size

    @property
    def max_chars(self) -> int:
        """Characters per Google call. The core sizes its chunks to this and `batch_size`, so one chunk is one call."""
        return MAX_CHARS_PER_CALL

    def languages(self, task: Task, model: str) -> Sequence[str]:
        """The API codes this adapter maps, for GET /v1/providers. Empty for transliteration and for a model that is not allowed."""
        if task is not Task.TRANSLATE or model not in self._translation_models:
            return ()
        return sorted(GOOGLE_LANGUAGE_CODES)

    def supports(self, task: Task, source: str, target: str, model: str) -> bool:
        if task is not Task.TRANSLATE:
            return False
        return (
            source != target
            and source in GOOGLE_LANGUAGE_CODES
            and target in GOOGLE_LANGUAGE_CODES
            and model in self._translation_models
        )

    async def translate(self, texts: Sequence[str], source: str, target: str, model: str) -> list[str]:
        if not self.supports(Task.TRANSLATE, source, target, model):
            raise ProviderError("Google does not support this language pair or model", ERROR_BAD_REQUEST)
        if len(texts) == 0:
            return []
        model_path = f"{self._parent}/models/{model}"
        source_code, target_code = GOOGLE_LANGUAGE_CODES[source], GOOGLE_LANGUAGE_CODES[target]
        translated: list[str] = []
        for batch in split_batches(texts, self._max_batch_size):
            translated.extend(await self._translate_batch(batch, source_code, target_code, model_path))
        return translated

    async def transliterate(self, texts: Sequence[str], source: str, target: str, model: str) -> list[str]:
        raise ProviderError("Google transliteration is not available", ERROR_BAD_REQUEST)

    async def aclose(self) -> None:
        transport = getattr(self._client, "transport", None)
        if transport is None:
            return
        closing = transport.close()
        if inspect.isawaitable(closing):
            await closing

    # ------------------------------------------------------------------ one batch
    async def _translate_batch(self, batch: list[str], source: str, target: str, model_path: str) -> list[str]:
        """One call, with retries. Output is checked to hold exactly one text per input."""
        response = await self._call_with_retries(batch, source, target, model_path)
        translations = response.translations
        if len(translations) != len(batch):
            raise ProviderError("Google returned a different number of translations than texts sent", ERROR_SERVICE)
        return [item.translated_text for item in translations]

    async def _call_with_retries(self, batch: list[str], source: str, target: str, model_path: str):
        attempt = 0
        while True:
            try:
                return await self._client.translate_text(
                    parent=self._parent,
                    contents=batch,
                    mime_type="text/plain",
                    source_language_code=source,
                    target_language_code=target,
                    model=model_path,
                    timeout=self._timeout,
                    retry=None,
                )
            except (gexc.GoogleAPICallError, gexc.RetryError, auth_exc.GoogleAuthError, OSError, ValueError) as exc:
                reason = type(exc).__name__
                if not _is_retryable(exc) or attempt >= self._max_retries:
                    log.warning("google translate failed", extra={"reason": reason, "attempts": attempt + 1})
                    raise ProviderError(f"Google translation failed ({reason})", _failure_kind(exc)) from None
                delay = self._backoff * (2 ** attempt)
                attempt += 1
                log.info("google translate will retry", extra={"reason": reason, "attempt": attempt, "delay_seconds": delay})
                await _backoff_sleep(delay)

