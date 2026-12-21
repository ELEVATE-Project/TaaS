"""The interface every provider implements, so that the API never knows which company is behind a call."""
from __future__ import annotations

import enum
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from translation_service.errors import ProviderError  # re-exported: adapters raise it

__all__ = ["Task", "Provider", "ProviderError", "Prediction", "TwoStepText", "Detector", "TransliterateTranslator"]


class Task(str, enum.Enum):
    TRANSLATE = "translate"
    TRANSLITERATE = "transliterate"

    @property
    def models_key(self) -> str:
        """'translation' or 'transliteration': the name used by Settings.models_for and the allow-list variables."""
        return "translation" if self is Task.TRANSLATE else "transliteration"


@runtime_checkable
class Provider(Protocol):
    """
    A provider turns a batch of texts into a batch of texts, one output per input, same order.

    Contract:
    - `translate` / `transliterate` raise ProviderError(kind) when the WHOLE batch failed after the adapter's own retries
      (5xx, 408, 429, timeouts and network errors are retried with backoff; other 4xx are not). They never return a list of a
      different length and never put request text, a token or a response body in an error message.
    - The adapter splits a call into batches of its own maximum size. It does NOT isolate a bad text: when a batch is rejected with
      kind bad_request the caller (translation_service.core) retries the texts one by one.
    - Language codes arrive as the API codes ('kn', 'hi', 'en', ...); the adapter maps them to its own (providers/languages.py).
    """

    name: str

    @property
    def batch_size(self) -> int:
        """Texts per provider request. The core splits the work into chunks of this size so that the chunks run in parallel
        (bounded by MAX_CONCURRENT_PROVIDER_CALLS) instead of one after another inside the adapter."""

    @property
    def max_chars(self) -> int | None:
        """Most characters the provider accepts in one request (all texts together), or None when it states no limit. The core never builds
        a chunk above it, so a chunk is exactly one provider request."""

    def languages(self, task: Task, model: str) -> Sequence[str] | None:
        """The language codes the model supports, for GET /v1/providers; None when the adapter cannot list them."""

    def models(self, task: Task) -> tuple[str, ...]:
        """The model names this deployment allows for the task."""

    def supports(self, task: Task, source: str, target: str, model: str) -> bool:
        """Whether the pair is supported by that model (False: the API answers 422 for the whole request, before any provider call)."""

    async def translate(self, texts: Sequence[str], source: str, target: str, model: str) -> list[str]: ...

    async def transliterate(self, texts: Sequence[str], source: str, target: str, model: str) -> list[str]: ...

    async def aclose(self) -> None: ...


@dataclass(frozen=True)
class Prediction:
    """One guess of a language detector: the language code (the provider's own code, lower case where it has none),
    the script as an ISO 15924 code ('Latn', 'Knda', ...) or None, and the confidence between 0 and 1."""
    language: str
    script: str | None
    confidence: float


@dataclass(frozen=True)
class TwoStepText:
    """The result of transliterate-then-translate for one text: the native-script spelling and the translation of it."""
    transliterated: str
    translated: str


@runtime_checkable
class Detector(Protocol):
    """Optional capability: language detection. A provider that has it adds these members to the Provider contract."""

    def detection_models(self) -> tuple[str, ...]:
        """The model names this deployment allows for detection (empty: detection is not offered)."""

    @property
    def detect_batch_size(self) -> int:
        """Texts per provider detection request (the core splits the work into chunks of this size)."""

    async def detect(self, texts: Sequence[str], model: str, top_k: int) -> list[list[Prediction]]:
        """One list of at most `top_k` predictions per text, best first, same order as the texts. Raises ProviderError like the
        other calls; never returns a different number of lists, never puts text in an error message."""


@runtime_checkable
class TransliterateTranslator(Protocol):
    """Optional capability: Romanized text to native script to another language in one provider call."""

    async def transliterate_translate(
        self, texts: Sequence[str], source: str, target: str, translation_model: str, transliteration_model: str,
    ) -> list[TwoStepText]:
        """`source` is the language the Romanized text is in (for example 'kn'); the transliteration goes from 'en' (Latin script)
        into `source`, the translation from `source` into `target`. One result per text, same order."""
