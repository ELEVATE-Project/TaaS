"""Fakes for the core API module tests: a provider that follows the Provider protocol, a Bhashini transport, a glossary applier."""
from __future__ import annotations

import asyncio
import json
from collections.abc import Callable, Sequence

import httpx

from translation_service.glossary.apply import GlossaryInput, GlossaryOutcome, GlossaryResult
from translation_service.providers.base import Task
from translation_service.schemas import Item

TRANSLATION_MODEL = "bhashini/bodhan/Indic-trans-v4"
TRANSLITERATION_MODEL = "ai4bharat/indicxlit--cpu-fsv2"
KN = "ವ್ಯವಸಾಯ"                 # the Kannada word for farming (allowed by the brief)
HI = "नमस्ते"


def make_items(*texts: str) -> list[Item]:
    return [Item(id=f"i{n}", text=text) for n, text in enumerate(texts)]


Handler = Callable[[Task, list[str]], list[str]]


def echo(task: Task, texts: list[str]) -> list[str]:
    return [f"EN:{text}" for text in texts]


class FakeProvider:
    """A provider with scripted behaviour. `handler(task, texts)` returns the outputs or raises ProviderError; every call is recorded and
    the highest number of calls that were running at the same time is kept in `peak`."""

    def __init__(self, *, name: str = "fake", translation_models: Sequence[str] = ("m1",), transliteration_models: Sequence[str] = ("x1",),
                 handler: Handler = echo, delay: float = 0.0, supported: bool = True,
                 batch_size: int = 10_000, max_chars: int | None = None, languages: Sequence[str] | None = None):
        self.name = name
        self._models = {Task.TRANSLATE: tuple(translation_models), Task.TRANSLITERATE: tuple(transliteration_models)}
        self.handler = handler
        self.delay = delay
        self.supported = supported
        self.batch_size = batch_size
        self.max_chars = max_chars
        self._languages = None if languages is None else tuple(languages)
        self.calls: list[tuple[Task, list[str]]] = []
        self.peak = 0
        self.running = 0
        self.closed = False

    def models(self, task: Task) -> tuple[str, ...]:
        return self._models[task]

    def supports(self, task: Task, source: str, target: str, model: str) -> bool:
        return self.supported and source != target

    def languages(self, task: Task, model: str) -> tuple[str, ...] | None:
        return self._languages

    async def translate(self, texts: Sequence[str], source: str, target: str, model: str) -> list[str]:
        return await self._call(Task.TRANSLATE, texts)

    async def transliterate(self, texts: Sequence[str], source: str, target: str, model: str) -> list[str]:
        return await self._call(Task.TRANSLITERATE, texts)

    async def aclose(self) -> None:
        self.closed = True

    async def _call(self, task: Task, texts: Sequence[str]) -> list[str]:
        self.calls.append((task, list(texts)))
        self.running += 1
        self.peak = max(self.peak, self.running)
        try:
            if self.delay > 0:
                await asyncio.sleep(self.delay)
            return self.handler(task, list(texts))
        finally:
            self.running -= 1


# ------------------------------------------------------------------------------------------------------------------ glossary
class FakeGlossary:
    """Records its calls and answers from `results` (item id -> GlossaryResult); an id without an entry is left unchanged."""

    def __init__(self, results: dict[str, GlossaryResult] | None = None, version: str | None = "v-test",
                 raises: BaseException | None = None):
        self.results = {} if results is None else results
        self.version = version
        self.raises = raises
        self.calls: list[dict] = []

    async def apply(self, *, tenant_id: str, mode: str, source_language: str, items: Sequence[GlossaryInput]) -> GlossaryOutcome:
        self.calls.append({"tenant_id": tenant_id, "mode": mode, "source_language": source_language, "items": list(items)})
        if self.raises is not None:
            raise self.raises
        answers = {i.id: self.results.get(i.id, GlossaryResult(id=i.id, text=i.output_text)) for i in items}
        return GlossaryOutcome(results=answers, version=self.version)


# ------------------------------------------------------------------------------------------------------------ Bhashini transport
def ok_body(targets: Sequence[str]) -> bytes:
    return json.dumps({"pipelineResponse": [{"output": [{"source": "x", "target": t} for t in targets]}]}).encode()


class Script:
    """An httpx handler. `script` is a list of (status, body) answers or exceptions, consumed one per request (the last repeats);
    without a script every request is answered with 'EN:<text>' for each text."""

    def __init__(self, script: list | None = None):
        self.script = script
        self.requests: list[tuple[dict, httpx.Headers]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content.decode("utf-8"))
        self.requests.append((payload, request.headers))
        if self.script is None:
            return httpx.Response(200, content=ok_body([f"EN:{i['source']}" for i in payload["inputData"]["input"]]))
        step = self.script[min(len(self.requests) - 1, len(self.script) - 1)]
        if isinstance(step, BaseException):
            raise step
        status, body = step
        return httpx.Response(status, content=body)

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self)
