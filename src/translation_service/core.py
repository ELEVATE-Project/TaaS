"""
The one place that runs a task (translate or transliterate) on a provider for a list of items.

Contract (used by /v1/translate, /v1/transliterate and /v1/compare):

    outcomes = await execute_task(task, provider=..., model=..., source=..., target=..., items=..., settings=...)

returns one ItemOutcome per item, same order. It never raises for a problem of one item: the outcome is `failed` with an error kind.
It raises ProviderError only when every call failed for a reason that is not about a text (outage, rejected credentials), so the
route can answer 502. The eligible texts are sent in chunks of provider.batch_size that run concurrently; a chunk rejected with
kind bad_request is retried text by text so one bad text does not hide the others. Texts longer than settings.MAX_TEXT_CHARS
fail without a call (bad_request). Concurrency is limited by MAX_CONCURRENT_PROVIDER_CALLS; settings.REQUEST_TIMEOUT_SECONDS
is the deadline of the whole request.
"""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass
from typing import Any

from translation_service.config import Settings
from translation_service.errors import ERROR_AUTH, ERROR_BAD_REQUEST, ERROR_QUOTA, ERROR_SERVICE, ProviderError
from translation_service.log import get_logger
from translation_service.providers.base import Detector, Prediction, Provider, Task, TransliterateTranslator, TwoStepText
from translation_service.schemas import Item, ItemError

Call = Callable[[list[str]], Awaitable[list[Any]]]
Convert = Callable[[Item, Any], "ItemOutcome"]

logger = get_logger(__name__)

# a failure of these kinds says nothing about the text: when it hits every item the provider is down or refuses us
OUTAGE_KINDS = (ERROR_SERVICE, ERROR_AUTH, ERROR_QUOTA)
TIMEOUT_MESSAGE = "request timeout"
UNEXPECTED_MESSAGE = "provider call failed"
BAD_ANSWER_MESSAGE = "provider returned an unexpected answer"
EMPTY_OUTPUT_MESSAGE = "provider returned an empty text"
NO_PREDICTION_MESSAGE = "provider returned no language for this text"
INVALID_OUTPUT_MESSAGE = "provider returned a text that is not valid Unicode"
# when this many single-text retries of a rejected chunk all fail bad_request too, the rejection is systematic (wrong URL, wrong model,
# unsupported shape), not one bad text: the rest of the chunk is not sent one by one
SYSTEMATIC_REJECTION_PROBES = 3


@dataclass(frozen=True)
class ItemOutcome:
    id: str
    status: str                       # 'ok' or 'failed'
    text: str | None = None
    error: ItemError | None = None
    transliterated_text: str | None = None            # transliterate-translate: the native-script spelling the translation was made from
    predictions: tuple[Prediction, ...] | None = None  # detection: the guesses, best first


def _ok(item: Item, text: str) -> ItemOutcome:
    return ItemOutcome(id=item.id, status="ok", text=text)


def _failed(item: Item, kind: str, message: str) -> ItemOutcome:
    return ItemOutcome(id=item.id, status="failed", error=ItemError(kind=kind, message=message))


def _from_output(item: Item, output: str) -> ItemOutcome:
    """An empty output for a text that had content, or one that cannot be written as UTF-8 (a lone surrogate would break the
    serialization of the whole response), is a failure of the provider for that item, never a result to store."""
    stripped = output.strip()
    if len(stripped) == 0:
        return _failed(item, ERROR_SERVICE, EMPTY_OUTPUT_MESSAGE)
    try:
        stripped.encode("utf-8")
    except UnicodeEncodeError:
        return _failed(item, ERROR_SERVICE, INVALID_OUTPUT_MESSAGE)
    return _ok(item, stripped)


async def _call(task: Task, provider: Provider, model: str, source: str, target: str, texts: list[str]) -> list[str]:
    """One provider call. The answer is checked here (a list of strings, one per text) so a provider that breaks its contract fails
    the batch instead of shifting results or raising from the middle of the merge."""
    if task is Task.TRANSLATE:
        outputs = await provider.translate(texts, source, target, model)
    else:
        outputs = await provider.transliterate(texts, source, target, model)
    if not isinstance(outputs, list) or any(not isinstance(output, str) for output in outputs):
        raise ProviderError(BAD_ANSWER_MESSAGE, ERROR_SERVICE)
    _check_count(outputs, texts)
    return outputs


def _check_count(outputs: list[Any], texts: list[str]) -> None:
    if len(outputs) != len(texts):
        raise ProviderError(f"asked for {len(texts)} outputs, got {len(outputs)}", ERROR_SERVICE)


async def execute_task(
    task: Task, *, provider: Provider, model: str, source: str, target: str, items: Sequence[Item], settings: Settings,
    limiter: asyncio.Semaphore,
) -> list[ItemOutcome]:
    """`limiter` is the semaphore of this provider for the whole service (app.state.provider_limiters[name]), so
    MAX_CONCURRENT_PROVIDER_CALLS bounds the calls of all requests to that provider together, and a provider that hangs cannot
    take the slots of another."""
    async def call(texts: list[str]) -> list[Any]:
        return await _call(task, provider, model, source, target, texts)

    return await _execute(items, call=call, convert=_from_output, batch_size=provider.batch_size, max_chars=provider.max_chars,
                          settings=settings, limiter=limiter)


async def execute_transliterate_translate(
    *, provider: TransliterateTranslator, translation_model: str, transliteration_model: str, source: str, target: str,
    items: Sequence[Item], settings: Settings, limiter: asyncio.Semaphore,
) -> list[ItemOutcome]:
    """Romanized texts of language `source` to `target`, through the native script, in one provider call per chunk. Same contract as
    execute_task; an item is ok only when both the spelling and the translation are real texts."""
    async def call(texts: list[str]) -> list[Any]:
        outputs = await provider.transliterate_translate(texts, source, target, translation_model, transliteration_model)
        if not isinstance(outputs, list) or any(not isinstance(output, TwoStepText) for output in outputs):
            raise ProviderError(BAD_ANSWER_MESSAGE, ERROR_SERVICE)
        if any(not isinstance(output.transliterated, str) or not isinstance(output.translated, str) for output in outputs):
            raise ProviderError(BAD_ANSWER_MESSAGE, ERROR_SERVICE)
        _check_count(outputs, texts)
        return outputs

    return await _execute(items, call=call, convert=_from_two_step, batch_size=provider.batch_size, max_chars=provider.max_chars,
                          settings=settings, limiter=limiter)


async def execute_detection(
    *, provider: Detector, model: str, top_k: int, items: Sequence[Item], settings: Settings, limiter: asyncio.Semaphore,
) -> list[ItemOutcome]:
    """The language of each text. Same contract as execute_task; an item whose answer holds no usable guess is failed (service)."""
    async def call(texts: list[str]) -> list[Any]:
        outputs = await provider.detect(texts, model, top_k)
        if not isinstance(outputs, list) or any(
                not isinstance(guesses, list) or any(not isinstance(guess, Prediction) for guess in guesses) for guesses in outputs):
            raise ProviderError(BAD_ANSWER_MESSAGE, ERROR_SERVICE)
        _check_count(outputs, texts)
        return outputs

    return await _execute(items, call=call, convert=lambda item, output: _from_predictions(item, output, top_k),
                          batch_size=provider.detect_batch_size, max_chars=None, settings=settings, limiter=limiter)


async def _execute(items: Sequence[Item], *, call: Call, convert: Convert, batch_size: int, max_chars: int | None,
                   settings: Settings, limiter: asyncio.Semaphore) -> list[ItemOutcome]:
    """The shared run: too long texts fail without a call, the others go in chunks through `call` (one provider call per chunk,
    under the provider's limiter) and every output is turned into an outcome by `convert`."""
    outcomes: list[ItemOutcome | None] = [None] * len(items)
    eligible: list[int] = []
    for position, item in enumerate(items):
        if len(item.text) > settings.MAX_TEXT_CHARS:
            outcomes[position] = _failed(item, ERROR_BAD_REQUEST, f"text is longer than {settings.MAX_TEXT_CHARS} characters")
        else:
            eligible.append(position)

    if len(eligible) > 0:
        async def limited_call(texts: list[str]) -> list[Any]:
            async with limiter:
                return await call(texts)

        work = _run_eligible(limited_call, convert, batch_size, max_chars, items, eligible, outcomes)
        try:
            await asyncio.wait_for(work, timeout=settings.REQUEST_TIMEOUT_SECONDS)
        except asyncio.TimeoutError:
            # the work was cancelled: whatever finished stays, the rest fails (the outcomes list is filled as results arrive)
            unfinished = [position for position in eligible if outcomes[position] is None]
            logger.warning("request_timeout", seconds=settings.REQUEST_TIMEOUT_SECONDS, unfinished=len(unfinished))
            if len(unfinished) == len(eligible):
                raise ProviderError(TIMEOUT_MESSAGE, ERROR_SERVICE) from None
            for position in unfinished:
                outcomes[position] = _failed(items[position], ERROR_SERVICE, TIMEOUT_MESSAGE)

    return [outcome for outcome in outcomes if outcome is not None]


def _from_two_step(item: Item, output: TwoStepText) -> ItemOutcome:
    """Both the spelling and the translation must be real texts; the spelling is kept as the provider gave it (trimmed)."""
    translated = _from_output(item, output.translated)
    if translated.status == "failed":
        return translated
    spelled = _from_output(item, output.transliterated)
    if spelled.status == "failed":
        return spelled
    return ItemOutcome(id=item.id, status="ok", text=translated.text, transliterated_text=spelled.text)


def _encodable(value: str) -> bool:
    """False for a lone surrogate: it would make the serialization of the whole response fail."""
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _from_predictions(item: Item, guesses: list[Prediction], top_k: int) -> ItemOutcome:
    """The guesses sorted best first and cut to top_k (the provider already did, but the contract is checked here)."""
    usable = [guess for guess in guesses if len(guess.language.strip()) > 0 and 0.0 <= guess.confidence <= 1.0
              and _encodable(guess.language) and (guess.script is None or _encodable(guess.script))]
    if len(usable) == 0:
        return _failed(item, ERROR_SERVICE, NO_PREDICTION_MESSAGE)
    usable.sort(key=lambda guess: guess.confidence, reverse=True)
    return ItemOutcome(id=item.id, status="ok", predictions=tuple(usable[:top_k]))


def _chunks(items: Sequence[Item], eligible: list[int], batch_size: int, max_chars: int | None) -> list[list[int]]:
    """Consecutive positions in chunks of at most batch_size texts and, when the provider states a limit, at most max_chars characters
    in all. A text longer than max_chars alone still forms a chunk of its own (MAX_TEXT_CHARS bounds it)."""
    size = max(1, batch_size)
    chunks: list[list[int]] = []
    chars = 0
    for position in eligible:
        length = len(items[position].text)
        fits = len(chunks) > 0 and len(chunks[-1]) < size and (max_chars is None or chars + length <= max_chars)
        if fits:
            chunks[-1].append(position)
            chars += length
        else:
            chunks.append([position])
            chars = length
    return chunks


async def _run_eligible(call: Call, convert: Convert, batch_size: int, max_chars: int | None, items: Sequence[Item], eligible: list[int],
                        outcomes: list[ItemOutcome | None]) -> None:
    """Splits the eligible texts into chunks of the provider's batch size and character limit and sends the chunks concurrently
    (the limiter inside `call` bounds them); every result lands at its own position, so the order of the input is kept whatever
    finishes first. A chunk rejected with bad_request sends its texts alone; any other ProviderError fails every item of that chunk
    with its kind and message. When no item got a result and every failure was an outage kind, the first error is raised instead of
    being spread over the items."""
    chunks = _chunks(items, eligible, batch_size, max_chars)
    errors: dict[int, ProviderError] = {}
    await _gather_all(_run_chunk(call, convert, items, chunk, outcomes, errors) for chunk in chunks)

    if len(errors) == len(eligible) and all(exc.kind in OUTAGE_KINDS for exc in errors.values()):
        raise errors[eligible[0]]


async def _gather_all(coroutines: Iterable[Awaitable[None]]) -> None:
    """Runs the coroutines together. Whatever ends this early (an error, the request deadline) cancels the ones still running and
    waits for them, so nothing keeps calling the provider or holding a limiter slot after the caller has the answer."""
    tasks = [asyncio.ensure_future(coroutine) for coroutine in coroutines]
    try:
        await asyncio.gather(*tasks)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def _run_chunk(call: Call, convert: Convert, items: Sequence[Item], chunk: list[int], outcomes: list[ItemOutcome | None],
                     errors: dict[int, ProviderError]) -> None:
    try:
        outputs = await call([items[position].text for position in chunk])
    except ProviderError as exc:
        if exc.kind == ERROR_BAD_REQUEST and len(chunk) > 1:
            logger.warning("batch_rejected_retrying_one_by_one", texts=len(chunk), reason=exc.message)
            await _retry_one_by_one(call, convert, items, chunk, exc, outcomes, errors)
        else:
            for position in chunk:
                _record_error(items, position, exc, outcomes, errors)
    except Exception as exc:
        _record_unexpected(items, chunk, exc, outcomes, errors)
    else:
        for position, output in zip(chunk, outputs, strict=True):
            outcomes[position] = convert(items[position], output)


async def _retry_one_by_one(call: Call, convert: Convert, items: Sequence[Item], chunk: list[int], rejection: ProviderError,
                            outcomes: list[ItemOutcome | None], errors: dict[int, ProviderError]) -> None:
    """The first texts go alone. When all of them are rejected with bad_request as well the rejection is not about one text, so the
    rest of the chunk fails the same way without more calls (a wrong URL or model would otherwise cost one call per text)."""
    probes, rest = chunk[:SYSTEMATIC_REJECTION_PROBES], chunk[SYSTEMATIC_REJECTION_PROBES:]
    await _gather_all(_run_one(call, convert, items, position, outcomes, errors) for position in probes)
    if len(rest) == 0:
        return
    if all(position in errors and errors[position].kind == ERROR_BAD_REQUEST for position in probes):
        logger.warning("batch_rejected_systematically", skipped=len(rest))
        for position in rest:
            _record_error(items, position, errors[probes[0]], outcomes, errors)
        return
    await _gather_all(_run_one(call, convert, items, position, outcomes, errors) for position in rest)


async def _run_one(call: Call, convert: Convert, items: Sequence[Item], position: int, outcomes: list[ItemOutcome | None],
                   errors: dict[int, ProviderError]) -> None:
    try:
        outputs = await call([items[position].text])
    except ProviderError as exc:
        _record_error(items, position, exc, outcomes, errors)
    except Exception as exc:
        _record_unexpected(items, [position], exc, outcomes, errors)
    else:
        outcomes[position] = convert(items[position], outputs[0])


def _record_error(items: Sequence[Item], position: int, exc: ProviderError, outcomes: list[ItemOutcome | None],
                  errors: dict[int, ProviderError]) -> None:
    """The failure is written at once, not at the end: after a deadline the finished chunks keep their own error, not 'timeout'."""
    errors[position] = exc
    outcomes[position] = _failed(items[position], exc.kind, exc.message)


def _record_unexpected(items: Sequence[Item], positions: list[int], exc: Exception, outcomes: list[ItemOutcome | None],
                       errors: dict[int, ProviderError]) -> None:
    """A bug or a broken provider must not turn into a 500 with half done work. One log line per call, with the class name only; the
    message is generic: str(exc) could hold request text."""
    logger.error("provider_call_unexpected_error", error_class=type(exc).__name__, texts=len(positions))
    failure = ProviderError(UNEXPECTED_MESSAGE, ERROR_SERVICE)
    for position in positions:
        _record_error(items, position, failure, outcomes, errors)
