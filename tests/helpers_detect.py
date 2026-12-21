"""Fakes for the detection and transliterate-translate tests: a provider with both optional capabilities and the Bhashini answers of
the two new calls. Texts are made-up sentences."""
from __future__ import annotations

import asyncio
import json
from collections.abc import Callable, Sequence
from typing import Any

from tests.helpers_core import FakeProvider
from translation_service.providers.base import Prediction, TwoStepText

DETECTION_MODEL = "bhashini/indic-lang-detection-all"
IIIT_DETECTION_MODEL = "bhashini/iiiith/indic-lang-detection-all"
TLD_MODEL = "bhashini/indic/tld"
ROMAN_KN = "nanage shikshaka aagabeku"                    # Romanized Kannada, made up
NATIVE_KN = "ನನಗೆ ಶಿಕ್ಷಕ ಆಗಬೇಕು"
ENGLISH_KN = "I want to be a teacher."

DetectHandler = Callable[[list[str], str, int], list[list[Prediction]]]
TwoStepHandler = Callable[[list[str]], list[TwoStepText]]


def kannada_guess(texts: list[str], model: str, top_k: int) -> list[list[Prediction]]:
    return [[Prediction(language="kn", script="Knda", confidence=0.9), Prediction(language="hi", script="Deva", confidence=0.05)][:top_k]
            for _ in texts]


def two_steps(texts: list[str]) -> list[TwoStepText]:
    return [TwoStepText(transliterated=f"NATIVE:{text}", translated=f"EN:{text}") for text in texts]


class FakeFullProvider(FakeProvider):
    """A provider that detects languages and does Romanized text to another language, with scripted answers. Calls are recorded in
    `detect_calls` (texts, model, top_k) and `two_step_calls` (texts, source, target, translation model, transliteration model)."""

    def __init__(self, *, detection_models: Sequence[str] = ("d1",), detect_handler: DetectHandler = kannada_guess,
                 two_step_handler: TwoStepHandler = two_steps, detect_batch_size: int = 10_000, **kwargs: Any):
        kwargs.setdefault("translation_models", ("m1",))
        kwargs.setdefault("transliteration_models", ("x1",))
        super().__init__(**kwargs)
        self._detection_models = tuple(detection_models)
        self.detect_handler = detect_handler
        self.two_step_handler = two_step_handler
        self.detect_batch_size = detect_batch_size
        self.detect_calls: list[tuple[list[str], str, int]] = []
        self.two_step_calls: list[tuple[list[str], str, str, str, str]] = []

    def detection_models(self) -> tuple[str, ...]:
        return self._detection_models

    async def detect(self, texts: Sequence[str], model: str, top_k: int) -> list[list[Prediction]]:
        self.detect_calls.append((list(texts), model, top_k))
        return await self._answer(lambda: self.detect_handler(list(texts), model, top_k))

    async def transliterate_translate(self, texts: Sequence[str], source: str, target: str, translation_model: str,
                                      transliteration_model: str) -> list[TwoStepText]:
        self.two_step_calls.append((list(texts), source, target, translation_model, transliteration_model))
        return await self._answer(lambda: self.two_step_handler(list(texts)))

    async def _answer(self, make: Callable[[], Any]) -> Any:
        self.running += 1
        self.peak = max(self.peak, self.running)
        try:
            if self.delay > 0:
                await asyncio.sleep(self.delay)
            return make()
        finally:
            self.running -= 1


class DetectOnlyProvider(FakeProvider):
    """Has the Detector members but not transliterate_translate."""

    def __init__(self, **kwargs: Any):
        super().__init__(**kwargs)
        self.detect_batch_size = 1

    def detection_models(self) -> tuple[str, ...]:
        return ("d1",)

    async def detect(self, texts: Sequence[str], model: str, top_k: int) -> list[list[Prediction]]:
        return kannada_guess(list(texts), model, top_k)


# ------------------------------------------------------------------------------------------------------- Bhashini answers
def detection_body(guesses: Sequence[Sequence[dict[str, Any]]]) -> bytes:
    """The answer of a txt-lang-detection task: one `langPrediction` list per text."""
    return json.dumps({"pipelineResponse": [{"taskType": "txt-lang-detection",
                                            "output": [{"source": "x", "langPrediction": list(item)} for item in guesses]}]}).encode()


def guess(code: Any = "kn", score: Any = 0.9, script: Any = "Knda") -> dict[str, Any]:
    """One langPrediction entry; a key whose value is None is left out."""
    entry = {"langCode": code, "langScore": score, "scriptCode": script}
    return {key: value for key, value in entry.items() if value is not None}


def two_step_body(spelled: Sequence[Any], translated: Sequence[Any]) -> bytes:
    """The answer of a transliteration task followed by a translation task (a list `target` is the candidates of the spelling)."""
    return json.dumps({"pipelineResponse": [
        {"taskType": "transliteration", "output": [{"source": "x", "target": item} for item in spelled]},
        {"taskType": "translation", "output": [{"source": "x", "target": item} for item in translated]}]}).encode()
