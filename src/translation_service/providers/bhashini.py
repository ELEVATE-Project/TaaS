"""
Bhashini (Dhruva pipeline) adapter, a port of the client of the in-process translation step.

Safety rules: the token is sent only as the Authorization header (the raw token, no 'Bearer') and never appears in an exception, a
log line or a repr; error messages carry the HTTP status or the error class only, never request text and never the response body.

Hardening: only https:// URLs are accepted, redirects are never followed (a redirect would forward the Authorization header to
another host), and a response body is read up to MAX_RESPONSE_BYTES only.

The adapter is async on httpx (not urllib in a thread) so that the overall request deadline of translation_service.core really
cancels a call in flight instead of leaving a thread behind.
"""
from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Sequence
from typing import Any
from urllib.parse import urlsplit

import httpx

from translation_service.config import Settings
from translation_service.errors import ERROR_AUTH, ERROR_BAD_REQUEST, ERROR_QUOTA, ERROR_SERVICE, ProviderError
from translation_service.providers.base import Task
from translation_service.providers.languages import languages_of, supports_pair

logger = logging.getLogger(__name__)

RETRIED_CLIENT_STATUSES = (408, 429)         # the only 4xx answers worth another try
AUTH_STATUSES = (401, 403)
# the server or the route rejects the shape of the request (wrong URL, unknown route or method, body too large, wrong content type),
# not one text: sending the texts one by one cannot help, so these are service failures
REQUEST_SHAPE_STATUSES = (404, 405, 413, 415)
MAX_RESPONSE_BYTES = 5 * 1024 * 1024         # a response body larger than this is an error, never read to the end

_TASK_TYPES = {Task.TRANSLATE: "translation", Task.TRANSLITERATE: "transliteration"}


class _Retryable(Exception):
    """Internal: this attempt failed in a way worth another try. `reason` is already safe to log and to return."""

    def __init__(self, reason: str, kind: str = ERROR_SERVICE):
        super().__init__(reason)
        self.reason = reason
        self.kind = kind


class BhashiniProvider:
    """Provider on the Bhashini Dhruva pipeline.

    A call is split into batches of at most BHASHINI_MAX_BATCH_SIZE texts. A failed attempt (5xx, 408, 429, timeout, network error,
    an unparsable body) is retried up to BHASHINI_MAX_RETRIES more times with exponential backoff
    (PROVIDER_RETRY_BACKOFF_SECONDS * 2^n); other 4xx answers, a redirect, a too large response, a wrong output count and a wrong
    output shape fail at once. Failures raise ProviderError with kind auth (401, 403), quota (429 after the retries), bad_request
    (400, 422 and the like: the texts of that batch are not accepted, the caller may retry them one by one to find the culprit) or
    service (everything else, including 404, 405, 413 and 415, which reject the request itself and not one text).
    (everything else). The adapter never splits a failed batch itself: the core isolates a bad text, so an outage or a wrong token
    never multiplies the calls.
    """

    name = "bhashini"

    def __init__(self, settings: Settings, *, transport: httpx.AsyncBaseTransport | None = None):
        token = settings.BHASHINI_TOKEN.get_secret_value().strip()
        if len(token) == 0:
            raise ValueError("BhashiniProvider needs a non-empty BHASHINI_TOKEN")
        url = settings.BHASHINI_URL.strip()
        parts = urlsplit(url)
        if parts.scheme.lower() != "https" or parts.hostname is None:
            raise ValueError("BHASHINI_URL must be an https:// URL")
        self._token = token
        self._url = url
        self._settings = settings
        self._max_retries = settings.BHASHINI_MAX_RETRIES
        self._backoff_seconds = settings.PROVIDER_RETRY_BACKOFF_SECONDS
        self._max_batch_size = settings.BHASHINI_MAX_BATCH_SIZE
        self._client = httpx.AsyncClient(transport=transport, timeout=settings.BHASHINI_TIMEOUT_SECONDS, follow_redirects=False)

    def __repr__(self) -> str:
        return (f"BhashiniProvider(url={self._url!r}, max_batch_size={self._max_batch_size}, "
                f"max_retries={self._max_retries})")

    @property
    def batch_size(self) -> int:
        """Texts per provider request: the core sends chunks of this size concurrently."""
        return self._max_batch_size

    @property
    def max_chars(self) -> int | None:
        """Bhashini states no limit on the characters of a request (MAX_TEXT_CHARS bounds each text)."""
        return None

    # ------------------------------------------------------------------ what the deployment allows
    def models(self, task: Task) -> tuple[str, ...]:
        return self._settings.models_for(self.name, task.models_key)

    def supports(self, task: Task, source: str, target: str, model: str) -> bool:
        return supports_pair(model, source, target)

    def languages(self, task: Task, model: str) -> tuple[str, ...] | None:
        """The language codes of a model, sorted, for GET /v1/providers; None when the model has no entry in the table."""
        known = languages_of(model)
        return None if known is None else tuple(sorted(known))

    # ------------------------------------------------------------------ calls
    async def translate(self, texts: Sequence[str], source: str, target: str, model: str) -> list[str]:
        """Source language to target language. One output per input, same order."""
        return await self._run(Task.TRANSLATE, texts, source, target, model)

    async def transliterate(self, texts: Sequence[str], source: str, target: str, model: str) -> list[str]:
        """Spelling in another script (en to kn for Romanized text, kn to en for a place name). One output per input, same order."""
        return await self._run(Task.TRANSLITERATE, texts, source, target, model)

    async def aclose(self) -> None:
        await self._client.aclose()

    async def _run(self, task: Task, texts: Sequence[str], source: str, target: str, model: str) -> list[str]:
        for text in texts:
            if not isinstance(text, str):
                raise ValueError("texts must be strings")
        if len(texts) == 0:
            return []
        # the model goes into the request as the serviceId: a name outside the allow-list is never forwarded
        if model not in self.models(task):
            raise ProviderError(f"model is not allowed for {task.models_key}", ERROR_BAD_REQUEST)
        if not self.supports(task, source, target, model):
            raise ProviderError(f"language pair {source}->{target} is not supported by the model", ERROR_BAD_REQUEST)
        pipeline_task = {
            "taskType": _TASK_TYPES[task],
            "config": {"language": {"sourceLanguage": source, "targetLanguage": target}, "serviceId": model},
        }
        outputs: list[str] = []
        for start in range(0, len(texts), self._max_batch_size):
            outputs.extend(await self._batch(pipeline_task, texts[start:start + self._max_batch_size]))
        return outputs

    async def _batch(self, pipeline_task: dict[str, Any], texts: Sequence[str]) -> list[str]:
        body = json.dumps({"pipelineTasks": [pipeline_task], "inputData": {"input": [{"source": t} for t in texts]}}).encode("utf-8")
        headers = {"accept": "*/*", "content-type": "application/json", "Authorization": self._token}
        attempts = self._max_retries + 1
        for attempt in range(attempts):
            try:
                return await self._attempt(body, headers, len(texts))
            except _Retryable as exc:
                if attempt + 1 >= attempts:
                    raise ProviderError(f"{exc.reason} (gave up after {attempts} attempt(s))", exc.kind) from None
                logger.warning("bhashini %s: %s, retry %d of %d", pipeline_task["taskType"], exc.reason, attempt + 1, self._max_retries)
                await asyncio.sleep(self._backoff_seconds * (2 ** attempt))
        raise ProviderError("no attempt was made")     # unreachable: attempts >= 1

    async def _attempt(self, body: bytes, headers: dict[str, str], expected: int) -> list[str]:
        try:
            async with self._client.stream("POST", self._url, content=body, headers=headers) as response:
                status = response.status_code
                # the body of an error answer is never read: it is not needed and may echo the request
                payload = await _read_capped(response) if 200 <= status < 300 else b""
        except (httpx.TimeoutException, TimeoutError):
            raise _Retryable("timeout") from None
        except (httpx.TransportError, OSError) as exc:
            raise _Retryable(f"network error ({type(exc).__name__})") from None
        except Exception as exc:                    # a transport bug: only the class is reported, the cause is dropped
            raise ProviderError(f"unexpected transport error ({type(exc).__name__})") from None
        if len(payload) > MAX_RESPONSE_BYTES:
            raise ProviderError(f"response body larger than {MAX_RESPONSE_BYTES} bytes", ERROR_SERVICE)
        if 200 <= status < 300:
            return _outputs(payload, expected)
        if status == 429:
            raise _Retryable(f"HTTP {status}", ERROR_QUOTA)
        if status >= 500 or status in RETRIED_CLIENT_STATUSES:
            raise _Retryable(f"HTTP {status}")
        if status in AUTH_STATUSES:
            raise ProviderError(f"HTTP {status}", ERROR_AUTH)
        if status in REQUEST_SHAPE_STATUSES:
            raise ProviderError(f"HTTP {status}", ERROR_SERVICE)
        if 400 <= status < 500:
            raise ProviderError(f"HTTP {status}", ERROR_BAD_REQUEST)
        raise ProviderError(f"HTTP {status} (redirects are not followed)", ERROR_SERVICE)


async def _read_capped(response: httpx.Response) -> bytes:
    """The body up to one byte more than the cap: that extra byte tells 'too large' without reading the rest."""
    buffer = bytearray()
    async for chunk in response.aiter_bytes():
        buffer.extend(chunk)
        if len(buffer) > MAX_RESPONSE_BYTES:
            break
    return bytes(buffer)


def _outputs(payload: bytes, expected: int) -> list[str]:
    try:
        data = json.loads(payload.decode("utf-8"))
    except ValueError:                              # JSONDecodeError and UnicodeDecodeError are ValueErrors
        raise _Retryable("malformed JSON response") from None
    try:
        items = data["pipelineResponse"][0]["output"]
    except (KeyError, IndexError, TypeError):
        raise ProviderError("unexpected response shape") from None
    if not isinstance(items, list):
        raise ProviderError("unexpected response shape")
    results: list[str] = []
    for item in items:
        target = item.get("target") if isinstance(item, dict) else None
        if isinstance(target, list):
            target = target[0] if len(target) > 0 else None
        if not isinstance(target, str):
            raise ProviderError("output item without a text target")
        results.append(target)
    if len(results) != expected:
        raise ProviderError(f"asked for {expected} outputs, got {len(results)}")
    return results
