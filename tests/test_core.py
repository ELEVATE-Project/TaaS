"""execute_task: limits, isolation of a bad text, outages, concurrency and the overall deadline, with fake providers."""
from __future__ import annotations

import asyncio

import pytest
import structlog

from tests.conftest import make_settings
from tests.helpers_core import FakeProvider, echo, make_items
from tests.helpers_detect import FakeFullProvider, kannada_guess, two_steps
from translation_service.core import ItemOutcome, _gather_all, execute_detection, execute_task, execute_transliterate_translate
from translation_service.errors import ERROR_AUTH, ERROR_BAD_REQUEST, ERROR_QUOTA, ERROR_SERVICE, ProviderError
from translation_service.providers.base import Prediction, Task, TwoStepText


async def run(provider: FakeProvider, items, task: Task = Task.TRANSLATE, limiter: asyncio.Semaphore | None = None,
              **settings) -> list[ItemOutcome]:
    if "REQUEST_TIMEOUT_SECONDS" in settings:          # the settings refuse a provider timeout above the request deadline
        settings.setdefault("BHASHINI_TIMEOUT_SECONDS", settings["REQUEST_TIMEOUT_SECONDS"])
        settings.setdefault("GOOGLE_TIMEOUT_SECONDS", settings["REQUEST_TIMEOUT_SECONDS"])
    configured = make_settings(**settings)
    limiter = limiter if limiter is not None else asyncio.Semaphore(configured.MAX_CONCURRENT_PROVIDER_CALLS)
    return await execute_task(task, provider=provider, model="m1", source="kn", target="en", items=items, settings=configured,
                              limiter=limiter)


def poisoned(*bad: str, kind: str = ERROR_BAD_REQUEST):
    """A handler that rejects every call that holds one of the `bad` texts, the way a provider rejects a batch with a bad text."""
    def handler(task: Task, texts: list[str]) -> list[str]:
        if any(text in bad for text in texts):
            raise ProviderError("HTTP 400", kind)
        return echo(task, texts)
    return handler


def failing(kind: str, message: str = "HTTP 500"):
    def handler(task: Task, texts: list[str]) -> list[str]:
        raise ProviderError(message, kind)
    return handler


# --- the happy path ----------------------------------------------------------------------------------------------------------

async def test_one_outcome_per_item_in_order_with_one_call():
    provider = FakeProvider()
    outcomes = await run(provider, make_items("a", "b", "c"))
    assert [(o.id, o.status, o.text, o.error) for o in outcomes] == [
        ("i0", "ok", "EN:a", None), ("i1", "ok", "EN:b", None), ("i2", "ok", "EN:c", None)]
    assert provider.calls == [(Task.TRANSLATE, ["a", "b", "c"])]


async def test_transliterate_uses_the_transliterate_call():
    provider = FakeProvider()
    await run(provider, make_items("a"), Task.TRANSLITERATE)
    assert provider.calls == [(Task.TRANSLITERATE, ["a"])]


async def test_no_items_no_call():
    provider = FakeProvider()
    assert await run(provider, []) == []
    assert provider.calls == []


async def test_outputs_are_stripped():
    provider = FakeProvider(handler=lambda task, texts: [f"  {t}\n" for t in texts])
    assert [o.text for o in await run(provider, make_items("a"))] == ["a"]


async def test_the_arguments_reach_the_provider():
    seen = []

    class Spy(FakeProvider):
        async def translate(self, texts, source, target, model):
            seen.append((source, target, model))
            return await super().translate(texts, source, target, model)

    await run(Spy(), make_items("a"))
    assert seen == [("kn", "en", "m1")]


# --- length limit ------------------------------------------------------------------------------------------------------------

async def test_a_text_over_the_limit_fails_without_a_call_and_without_echoing_it():
    provider = FakeProvider()
    text = "x" * 11
    (outcome,) = await run(provider, make_items(text), MAX_TEXT_CHARS=10)
    assert outcome.status == "failed" and outcome.text is None
    assert outcome.error.kind == ERROR_BAD_REQUEST
    assert outcome.error.message == "text is longer than 10 characters"
    assert text not in outcome.error.message
    assert provider.calls == []


async def test_a_text_of_exactly_the_limit_is_sent():
    provider = FakeProvider()
    (outcome,) = await run(provider, make_items("x" * 10), MAX_TEXT_CHARS=10)
    assert outcome.status == "ok" and len(provider.calls) == 1


async def test_the_limit_counts_characters_not_bytes():
    provider = FakeProvider()
    text = "ವ್ಯವಸಾಯ"                         # 7 characters, 21 bytes
    assert len(text) == 7 and len(text.encode("utf-8")) > 10
    (outcome,) = await run(provider, make_items(text), MAX_TEXT_CHARS=7)
    assert outcome.status == "ok"
    (outcome,) = await run(provider, make_items(text), MAX_TEXT_CHARS=6)
    assert outcome.status == "failed"


async def test_only_the_eligible_texts_are_sent_and_order_is_kept():
    provider = FakeProvider()
    outcomes = await run(provider, make_items("ok1", "y" * 20, "ok2"), MAX_TEXT_CHARS=5)
    assert [o.status for o in outcomes] == ["ok", "failed", "ok"]
    assert [o.id for o in outcomes] == ["i0", "i1", "i2"]
    assert provider.calls == [(Task.TRANSLATE, ["ok1", "ok2"])]


async def test_a_provider_outage_still_raises_when_some_items_were_too_long():
    with pytest.raises(ProviderError):
        await run(FakeProvider(handler=failing(ERROR_SERVICE)), make_items("ok", "y" * 20), MAX_TEXT_CHARS=5)


# --- a rejected batch is retried text by text ---------------------------------------------------------------------------------

async def test_a_bad_request_batch_is_retried_one_by_one_and_only_the_culprit_fails():
    provider = FakeProvider(handler=poisoned("bad"))
    outcomes = await run(provider, make_items("a", "bad", "c"))
    assert [o.status for o in outcomes] == ["ok", "failed", "ok"]
    assert outcomes[0].text == "EN:a" and outcomes[2].text == "EN:c"
    assert outcomes[1].error.kind == ERROR_BAD_REQUEST and outcomes[1].error.message == "HTTP 400"
    assert provider.calls[0] == (Task.TRANSLATE, ["a", "bad", "c"])
    assert sorted(texts[0] for _, texts in provider.calls[1:]) == ["a", "bad", "c"]
    assert all(len(texts) == 1 for _, texts in provider.calls[1:])


async def test_a_bad_request_for_a_single_text_is_not_retried():
    provider = FakeProvider(handler=poisoned("bad"))
    (outcome,) = await run(provider, make_items("bad"))
    assert outcome.status == "failed" and outcome.error.kind == ERROR_BAD_REQUEST
    assert len(provider.calls) == 1


async def test_when_every_text_is_rejected_the_failures_stay_per_item_and_nothing_is_raised():
    provider = FakeProvider(handler=failing(ERROR_BAD_REQUEST, "HTTP 422"))
    outcomes = await run(provider, make_items("a", "b"))
    assert [(o.status, o.error.kind, o.error.message) for o in outcomes] == [("failed", ERROR_BAD_REQUEST, "HTTP 422")] * 2
    assert len(provider.calls) == 3


async def test_the_one_by_one_pass_keeps_partial_success_and_a_failure_of_another_kind_per_item():
    def handler(task, texts):
        if len(texts) > 1:
            raise ProviderError("HTTP 400", ERROR_BAD_REQUEST)
        if texts[0] == "down":
            raise ProviderError("HTTP 503 (gave up after 4 attempt(s))", ERROR_SERVICE)
        return echo(task, texts)

    outcomes = await run(FakeProvider(handler=handler), make_items("a", "down", "c"))
    assert [o.status for o in outcomes] == ["ok", "failed", "ok"]
    assert outcomes[1].error.kind == ERROR_SERVICE


async def test_when_the_provider_dies_during_the_one_by_one_pass_the_outage_is_raised():
    def handler(task, texts):
        raise ProviderError("HTTP 400" if len(texts) > 1 else "HTTP 503", ERROR_BAD_REQUEST if len(texts) > 1 else ERROR_SERVICE)

    with pytest.raises(ProviderError) as err:
        await run(FakeProvider(handler=handler), make_items("a", "b"))
    assert err.value.kind == ERROR_SERVICE


async def test_bad_request_failures_mixed_with_service_failures_stay_per_item():
    def handler(task, texts):
        if len(texts) > 1:
            raise ProviderError("HTTP 400", ERROR_BAD_REQUEST)
        raise ProviderError("HTTP 400" if texts[0] == "a" else "HTTP 503", ERROR_BAD_REQUEST if texts[0] == "a" else ERROR_SERVICE)

    outcomes = await run(FakeProvider(handler=handler), make_items("a", "b"))
    assert [o.error.kind for o in outcomes] == [ERROR_BAD_REQUEST, ERROR_SERVICE]


# --- outages ------------------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("kind", [ERROR_SERVICE, ERROR_AUTH, ERROR_QUOTA])
async def test_an_outage_raises_with_one_call_and_never_multiplies_the_calls(kind):
    provider = FakeProvider(handler=failing(kind, "HTTP 599"))
    with pytest.raises(ProviderError) as err:
        await run(provider, make_items("a", "b", "c"))
    assert err.value.kind == kind and err.value.message == "HTTP 599"
    assert len(provider.calls) == 1


async def test_a_wrong_output_count_is_a_service_failure_of_the_whole_call():
    provider = FakeProvider(handler=lambda task, texts: ["only one"])
    with pytest.raises(ProviderError, match="asked for 2 outputs, got 1") as err:
        await run(provider, make_items("a", "b"))
    assert err.value.kind == ERROR_SERVICE


# --- empty outputs ------------------------------------------------------------------------------------------------------------

async def test_an_empty_output_fails_that_item_only():
    provider = FakeProvider(handler=lambda task, texts: ["  " if t == "b" else f"EN:{t}" for t in texts])
    outcomes = await run(provider, make_items("a", "b"))
    assert [o.status for o in outcomes] == ["ok", "failed"]
    assert outcomes[1].error.kind == ERROR_SERVICE and outcomes[1].error.message == "provider returned an empty text"


async def test_empty_outputs_for_every_item_are_per_item_failures_and_not_an_outage():
    outcomes = await run(FakeProvider(handler=lambda task, texts: [""] * len(texts)), make_items("a", "b"))
    assert [o.status for o in outcomes] == ["failed", "failed"]


# --- concurrency and deadline ------------------------------------------------------------------------------------------------

def rejecting_batches(task: Task, texts: list[str]) -> list[str]:
    """Rejects every call of more than one text, so the core falls back to one call per text."""
    if len(texts) > 1:
        raise ProviderError("HTTP 400", ERROR_BAD_REQUEST)
    return echo(task, texts)


@pytest.mark.parametrize("limit", [1, 2, 3])
async def test_concurrent_provider_calls_never_exceed_the_limit(limit):
    provider = FakeProvider(handler=rejecting_batches, delay=0.01)
    outcomes = await run(provider, make_items(*[f"t{n}" for n in range(8)]), MAX_CONCURRENT_PROVIDER_CALLS=limit)
    assert all(o.status == "ok" for o in outcomes)
    assert provider.peak == limit


async def test_the_single_text_calls_of_a_rejected_chunk_run_in_parallel_when_the_limit_allows():
    provider = FakeProvider(handler=rejecting_batches, delay=0.01)
    await run(provider, make_items(*[f"t{n}" for n in range(6)]), MAX_CONCURRENT_PROVIDER_CALLS=8)
    assert provider.peak == 3                       # the three probes together, then the rest together


async def test_a_request_where_every_call_hit_the_deadline_is_a_service_failure_of_the_whole_call():
    provider = FakeProvider(delay=5.0)
    with pytest.raises(ProviderError) as err:
        await run(provider, make_items("a", "b", "y" * 20), REQUEST_TIMEOUT_SECONDS=0.05, MAX_TEXT_CHARS=5)
    assert err.value.kind == ERROR_SERVICE and err.value.message == "request timeout"
    assert provider.running == 0                                   # the call was cancelled, not left running


async def test_a_too_long_text_keeps_its_own_reason_when_the_rest_of_the_request_times_out():
    class FirstChunkFast(FakeProvider):
        async def translate(self, texts, source, target, model):
            if texts[0] == "b":
                await asyncio.sleep(5)
            return await super().translate(texts, source, target, model)

    outcomes = await run(FirstChunkFast(batch_size=1), make_items("a", "b", "y" * 20), REQUEST_TIMEOUT_SECONDS=0.2, MAX_TEXT_CHARS=5)
    assert [o.status for o in outcomes] == ["ok", "failed", "failed"]
    assert outcomes[1].error.message == "request timeout" and outcomes[2].error.kind == ERROR_BAD_REQUEST


async def test_items_finished_before_the_deadline_keep_their_result():
    class SlowOne(FakeProvider):
        async def translate(self, texts, source, target, model):
            if len(texts) > 1:
                raise ProviderError("HTTP 400", ERROR_BAD_REQUEST)
            if texts[0] == "slow":
                await asyncio.sleep(5)
            return await super().translate(texts, source, target, model)

    outcomes = await run(SlowOne(), make_items("fast", "slow"), REQUEST_TIMEOUT_SECONDS=0.2)
    assert outcomes[0].status == "ok" and outcomes[0].text == "EN:fast"
    assert outcomes[1].error.message == "request timeout"


async def test_a_fast_request_is_not_affected_by_the_deadline():
    outcomes = await run(FakeProvider(), make_items("a"), REQUEST_TIMEOUT_SECONDS=5.0)
    assert outcomes[0].status == "ok"


# --- chunks of the provider's batch size, sent concurrently ------------------------------------------------------------------

class OutOfOrder(FakeProvider):
    """Earlier chunks take longer, so chunks finish in the reverse order of the input."""

    finished: list[str] = []

    async def translate(self, texts, source, target, model):
        await asyncio.sleep(0.05 if texts[0] == "t0" else 0.01)
        OutOfOrder.finished.append(texts[0])
        return await super().translate(texts, source, target, model)


async def test_the_texts_are_sent_in_chunks_of_the_batch_size():
    provider = FakeProvider(batch_size=3)
    outcomes = await run(provider, make_items(*[f"t{n}" for n in range(7)]))
    assert sorted(texts for _, texts in provider.calls) == [["t0", "t1", "t2"], ["t3", "t4", "t5"], ["t6"]]
    assert [o.text for o in outcomes] == [f"EN:t{n}" for n in range(7)]


@pytest.mark.parametrize("batch_size", [0, -4])
async def test_a_batch_size_below_one_is_treated_as_one(batch_size):
    provider = FakeProvider(batch_size=batch_size)
    await run(provider, make_items("a", "b"))
    assert [texts for _, texts in provider.calls] == [["a"], ["b"]]


async def test_two_hundred_items_make_twenty_calls_in_the_rounds_the_limit_allows():
    provider = FakeProvider(batch_size=10, delay=0.02)
    items = make_items(*[f"t{n}" for n in range(200)])
    started = asyncio.get_running_loop().time()
    outcomes = await run(provider, items, MAX_CONCURRENT_PROVIDER_CALLS=5)
    elapsed = asyncio.get_running_loop().time() - started
    assert len(provider.calls) == 20 and provider.peak == 5
    assert all(o.status == "ok" for o in outcomes)
    assert 4 * 0.02 <= elapsed < 20 * 0.02          # about 20 / 5 = 4 rounds, far from 20 sequential calls


async def test_the_results_keep_the_input_order_when_chunks_finish_out_of_order():
    OutOfOrder.finished = []
    provider = OutOfOrder(batch_size=2)
    outcomes = await run(provider, make_items(*[f"t{n}" for n in range(6)]))
    assert [o.id for o in outcomes] == [f"i{n}" for n in range(6)]
    assert [o.text for o in outcomes] == [f"EN:t{n}" for n in range(6)]
    assert OutOfOrder.finished[-1] == "t0"                    # the first chunk really finished last


async def test_one_bad_chunk_is_isolated_and_the_other_chunks_are_not_touched():
    provider = FakeProvider(batch_size=3, handler=poisoned("bad"))
    outcomes = await run(provider, make_items("a", "b", "c", "d", "bad", "f", "g", "h", "i"))
    assert [o.status for o in outcomes] == ["ok"] * 4 + ["failed"] + ["ok"] * 4
    chunk_calls = [texts for _, texts in provider.calls if len(texts) > 1]
    assert sorted(chunk_calls) == [["a", "b", "c"], ["d", "bad", "f"], ["g", "h", "i"]]
    assert sorted(texts[0] for _, texts in provider.calls if len(texts) == 1) == ["bad", "d", "f"]     # only the bad chunk is split


async def test_a_failing_chunk_does_not_raise_while_another_chunk_succeeded():
    def handler(task, texts):
        if "a" in texts:
            raise ProviderError("HTTP 503", ERROR_SERVICE)
        return echo(task, texts)

    outcomes = await run(FakeProvider(batch_size=1, handler=handler), make_items("a", "b"))
    assert [o.status for o in outcomes] == ["failed", "ok"]
    assert outcomes[0].error.kind == ERROR_SERVICE


async def test_an_outage_that_hits_every_chunk_raises():
    with pytest.raises(ProviderError) as err:
        await run(FakeProvider(batch_size=2, handler=failing(ERROR_QUOTA, "HTTP 429")), make_items("a", "b", "c", "d", "e"))
    assert err.value.kind == ERROR_QUOTA


async def test_the_deadline_cancels_unfinished_chunks_and_keeps_the_finished_ones():
    class SlowSecondChunk(FakeProvider):
        async def translate(self, texts, source, target, model):
            if texts[0] == "c":
                await asyncio.sleep(5)
            return await super().translate(texts, source, target, model)

    provider = SlowSecondChunk(batch_size=2)
    outcomes = await run(provider, make_items("a", "b", "c", "d"), REQUEST_TIMEOUT_SECONDS=0.2)
    assert [o.status for o in outcomes] == ["ok", "ok", "failed", "failed"]
    assert [o.error.message for o in outcomes[2:]] == ["request timeout"] * 2
    assert provider.running == 0


# --- a bug or a broken provider --------------------------------------------------------------------------------------------------

class Boom(FakeProvider):
    """Raises a non-ProviderError for the chunk that holds 'boom'; the other chunks take a little while."""

    def __init__(self, **kw):
        super().__init__(**kw)
        self.finished: list[str] = []

    async def translate(self, texts, source, target, model):
        if "boom" in texts:
            raise RuntimeError("secret text in the message")
        await asyncio.sleep(0.05)
        self.finished.append(texts[0])
        return await super().translate(texts, source, target, model)


async def test_an_unexpected_exception_fails_its_chunk_only_and_siblings_finish_before_the_call_returns():
    provider = Boom(batch_size=1)
    outcomes = await run(provider, make_items("boom", "a", "b"))
    assert [o.status for o in outcomes] == ["failed", "ok", "ok"]
    assert (outcomes[0].error.kind, outcomes[0].error.message) == (ERROR_SERVICE, "provider call failed")
    assert sorted(provider.finished) == ["a", "b"]                  # nothing is left running in the background


async def test_the_message_of_an_unexpected_exception_is_never_returned():
    outcomes = await run(Boom(batch_size=1), make_items("boom", "a"))
    assert "secret" not in repr(outcomes)


async def test_an_unexpected_exception_in_the_one_by_one_pass_fails_that_text_only():
    def handler(task, texts):
        if len(texts) > 1:
            raise ProviderError("HTTP 400", ERROR_BAD_REQUEST)
        if texts[0] == "boom":
            raise ValueError("x")
        return echo(task, texts)

    outcomes = await run(FakeProvider(handler=handler), make_items("a", "boom", "c"))
    assert [o.status for o in outcomes] == ["ok", "failed", "ok"]
    assert outcomes[1].error.message == "provider call failed"


async def test_unexpected_exceptions_in_every_chunk_are_an_outage():
    def handler(task, texts):
        raise RuntimeError("bug")

    with pytest.raises(ProviderError) as err:
        await run(FakeProvider(handler=handler, batch_size=1), make_items("a", "b"))
    assert (err.value.kind, err.value.message) == (ERROR_SERVICE, "provider call failed")


# --- one limiter for the whole service ------------------------------------------------------------------------------------------

async def test_two_requests_sharing_a_limiter_stay_within_it():
    provider = FakeProvider(batch_size=1, delay=0.02)
    limiter = asyncio.Semaphore(2)
    first, second = await asyncio.gather(
        run(provider, make_items(*[f"a{n}" for n in range(4)]), limiter=limiter, MAX_CONCURRENT_PROVIDER_CALLS=8),
        run(provider, make_items(*[f"b{n}" for n in range(4)]), limiter=limiter, MAX_CONCURRENT_PROVIDER_CALLS=8))
    assert all(o.status == "ok" for o in first + second)
    assert provider.peak == 2 and len(provider.calls) == 8


async def test_requests_with_their_own_limiters_add_up():
    provider = FakeProvider(batch_size=1, delay=0.02)
    await asyncio.gather(
        run(provider, make_items("a0", "a1"), limiter=asyncio.Semaphore(2)),
        run(provider, make_items("b0", "b1"), limiter=asyncio.Semaphore(2)))
    assert provider.peak == 4


# --- the provider's character limit ---------------------------------------------------------------------------------------------

async def test_chunks_never_hold_more_characters_than_the_provider_accepts():
    provider = FakeProvider(max_chars=100)
    await run(provider, make_items(*["x" * 60 for _ in range(3)]))
    assert [len(texts) for _, texts in provider.calls] == [1, 1, 1]


async def test_texts_that_fit_together_share_a_call():
    provider = FakeProvider(max_chars=100)
    await run(provider, make_items(*["x" * 40 for _ in range(4)]))
    assert [len(texts) for _, texts in provider.calls] == [2, 2]


async def test_a_text_above_the_character_limit_forms_its_own_chunk():
    provider = FakeProvider(max_chars=10)
    outcomes = await run(provider, make_items("a" * 4, "b" * 30, "c" * 4, "d" * 4))
    assert all(o.status == "ok" for o in outcomes)
    assert sorted(texts for _, texts in provider.calls) == [["a" * 4], ["b" * 30], ["c" * 4, "d" * 4]]


async def test_both_limits_apply_at_once():
    provider = FakeProvider(max_chars=1000, batch_size=2)
    await run(provider, make_items("a", "b", "c"))
    assert sorted(len(texts) for _, texts in provider.calls) == [1, 2]


# --- an answer that breaks the provider contract ----------------------------------------------------------------------------------

@pytest.mark.parametrize("answer", [[None], [5], [b"bytes"], ["fine", None], "EN", None, ("EN",)])
async def test_an_answer_that_is_not_a_list_of_strings_fails_the_chunk_as_a_service_error(answer):
    def handler(task, texts):
        return answer if "bad" in texts else echo(task, texts)

    outcomes = await run(FakeProvider(batch_size=1, handler=handler), make_items("bad", "a", "b"))
    assert [o.status for o in outcomes] == ["failed", "ok", "ok"]
    assert (outcomes[0].error.kind, outcomes[0].error.message) == (ERROR_SERVICE, "provider returned an unexpected answer")


async def test_a_bad_answer_in_every_chunk_is_an_outage():
    with pytest.raises(ProviderError, match="unexpected answer"):
        await run(FakeProvider(handler=lambda task, texts: [None] * len(texts)), make_items("a", "b"))


async def test_an_output_that_cannot_be_written_as_utf8_fails_that_item_only():
    outcomes = await run(FakeProvider(handler=lambda task, texts: ["ok", "bad \ud800 half"]), make_items("a", "b"))
    assert [o.status for o in outcomes] == ["ok", "failed"]
    assert (outcomes[1].error.kind, outcomes[1].error.message) == (ERROR_SERVICE, "provider returned a text that is not valid Unicode")
    assert outcomes[0].text.encode("utf-8")                         # what stays can be serialized


# --- nothing keeps running after the call returns -------------------------------------------------------------------------------

async def test_gather_all_cancels_and_awaits_the_siblings_when_one_fails():
    finished = []

    async def slow():
        await asyncio.sleep(0.1)
        finished.append("slow")

    async def boom():
        raise RuntimeError("x")

    with pytest.raises(RuntimeError):
        await _gather_all([slow(), boom(), slow()])
    await asyncio.sleep(0.2)
    assert finished == []


async def test_gather_all_waits_for_cancelled_children_before_it_returns_on_a_deadline():
    cleaned = []

    async def child():
        try:
            await asyncio.sleep(5)
        finally:
            await asyncio.sleep(0.01)               # cleanup that takes a moment
            cleaned.append(1)

    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(_gather_all([child(), child()]), timeout=0.05)
    assert cleaned == [1, 1]                            # both were finished with when the deadline error arrived


# --- a systematic rejection is not retried text by text ----------------------------------------------------------------------------

async def test_a_chunk_rejected_by_every_one_of_its_first_three_single_retries_is_not_retried_further():
    def handler(task, texts):
        raise ProviderError("HTTP 400", ERROR_BAD_REQUEST)

    provider = FakeProvider(handler=handler)
    outcomes = await run(provider, make_items(*[f"t{n}" for n in range(10)]))
    assert len(provider.calls) == 1 + 3                      # the chunk, then three probes; the other seven texts are not sent
    assert all(o.status == "failed" and o.error.kind == ERROR_BAD_REQUEST and o.error.message == "HTTP 400" for o in outcomes)


async def test_the_one_by_one_pass_goes_on_when_one_of_the_first_three_succeeds():
    provider = FakeProvider(handler=poisoned("t1", "t5", "t7"))
    outcomes = await run(provider, make_items(*[f"t{n}" for n in range(10)]))
    assert [o.status for o in outcomes] == ["ok", "failed", "ok", "ok", "ok", "failed", "ok", "failed", "ok", "ok"]
    assert len(provider.calls) == 1 + 10


async def test_a_chunk_of_three_or_fewer_is_always_tried_in_full():
    provider = FakeProvider(handler=failing(ERROR_BAD_REQUEST, "HTTP 400"))
    await run(provider, make_items("a", "b", "c"))
    assert len(provider.calls) == 1 + 3


async def test_only_the_rejected_chunk_is_cut_short():
    provider = FakeProvider(batch_size=5, handler=poisoned(*[f"t{n}" for n in range(5)]))
    outcomes = await run(provider, make_items(*[f"t{n}" for n in range(10)]))
    assert [o.status for o in outcomes] == ["failed"] * 5 + ["ok"] * 5


# --- logging ----------------------------------------------------------------------------------------------------------------------

async def test_an_unexpected_exception_is_logged_once_per_call_with_the_class_name_only():
    def handler(task, texts):
        raise RuntimeError("secret text in the message")

    with structlog.testing.capture_logs() as logs:
        with pytest.raises(ProviderError):
            await run(FakeProvider(batch_size=3, handler=handler), make_items("a", "b", "c"))
    unexpected = [entry for entry in logs if entry["event"] == "provider_call_unexpected_error"]
    assert len(unexpected) == 1
    assert unexpected[0]["error_class"] == "RuntimeError" and "secret" not in repr(logs)


# ================================================================================================================== detection
async def detect(provider, items, *, top_k: int = 1, limiter: asyncio.Semaphore | None = None, **settings) -> list[ItemOutcome]:
    if "REQUEST_TIMEOUT_SECONDS" in settings:
        settings.setdefault("BHASHINI_TIMEOUT_SECONDS", settings["REQUEST_TIMEOUT_SECONDS"])
        settings.setdefault("GOOGLE_TIMEOUT_SECONDS", settings["REQUEST_TIMEOUT_SECONDS"])
    configured = make_settings(**settings)
    limiter = limiter if limiter is not None else asyncio.Semaphore(configured.MAX_CONCURRENT_PROVIDER_CALLS)
    return await execute_detection(provider=provider, model="d1", top_k=top_k, items=items, settings=configured, limiter=limiter)


def guesses_for(*predictions: Prediction):
    return lambda texts, model, top_k: [list(predictions) for _ in texts]


def detect_failing(kind: str, message: str = "HTTP 500"):
    def handler(texts, model, top_k):
        raise ProviderError(message, kind)
    return handler


async def test_detection_returns_one_outcome_per_item_in_order_with_one_call():
    provider = FakeFullProvider()
    outcomes = await detect(provider, make_items("a", "b", "c"), top_k=2)
    assert [(o.id, o.status, o.text, o.error) for o in outcomes] == [
        ("i0", "ok", None, None), ("i1", "ok", None, None), ("i2", "ok", None, None)]
    assert all(o.predictions == (Prediction("kn", "Knda", 0.9), Prediction("hi", "Deva", 0.05)) for o in outcomes)
    assert provider.detect_calls == [(["a", "b", "c"], "d1", 2)]


async def test_detection_with_no_items_makes_no_call():
    provider = FakeFullProvider()
    assert await detect(provider, []) == []
    assert provider.detect_calls == []


async def test_detection_sorts_best_first_and_cuts_to_top_k_even_when_the_provider_did_not():
    wrong = guesses_for(Prediction("en", "Latn", 0.1), Prediction("kn", "Knda", 0.6), Prediction("hi", "Deva", 0.3))
    (outcome,) = await detect(FakeFullProvider(detect_handler=wrong), make_items("a"), top_k=2)
    assert [guess.language for guess in outcome.predictions] == ["kn", "hi"]
    (outcome,) = await detect(FakeFullProvider(detect_handler=wrong), make_items("a"), top_k=5)
    assert [guess.language for guess in outcome.predictions] == ["kn", "hi", "en"]


async def test_detection_drops_unusable_guesses_and_keeps_the_rest():
    bad = guesses_for(Prediction("", "Latn", 0.5), Prediction("  ", None, 0.5), Prediction("hi", None, 1.5), Prediction("ta", None, -0.1),
                      Prediction("kn", "Knda", 0.4))
    (outcome,) = await detect(FakeFullProvider(detect_handler=bad), make_items("a"), top_k=5)
    assert outcome.predictions == (Prediction("kn", "Knda", 0.4),)


@pytest.mark.parametrize("answer", [[], [Prediction("", None, 0.5)], [Prediction("kn", None, 2.0)]])
async def test_an_item_without_a_usable_guess_fails_alone_as_a_service_error(answer):
    def handler(texts, model, top_k):
        return [answer if text == "none" else kannada_guess([text], model, top_k)[0] for text in texts]

    outcomes = await detect(FakeFullProvider(detect_handler=handler), make_items("a", "none", "b"))
    assert [o.status for o in outcomes] == ["ok", "failed", "ok"]
    assert (outcomes[1].error.kind, outcomes[1].error.message) == (ERROR_SERVICE, "provider returned no language for this text")
    assert outcomes[1].predictions is None


async def test_when_no_text_gets_a_guess_it_is_a_failure_per_item_not_an_outage():
    outcomes = await detect(FakeFullProvider(detect_handler=lambda texts, model, top_k: [[] for _ in texts]), make_items("a", "b"))
    assert [o.status for o in outcomes] == ["failed", "failed"]


async def test_a_text_over_the_limit_fails_detection_without_a_call_and_without_echoing_it():
    provider = FakeFullProvider()
    outcomes = await detect(provider, make_items("ok", "y" * 11), MAX_TEXT_CHARS=10)
    assert [o.status for o in outcomes] == ["ok", "failed"]
    assert outcomes[1].error.kind == ERROR_BAD_REQUEST and outcomes[1].error.message == "text is longer than 10 characters"
    assert provider.detect_calls == [(["ok"], "d1", 1)]


async def test_detection_ignores_the_character_limit_of_the_provider_for_chunking():
    provider = FakeFullProvider(max_chars=3)           # translation limit; detection has none
    await detect(provider, make_items("aaaa", "bbbb", "cccc"))
    assert len(provider.detect_calls) == 1


async def test_a_rejected_detection_batch_is_retried_one_by_one_and_only_the_culprit_fails():
    def handler(texts, model, top_k):
        if "bad" in texts:
            raise ProviderError("HTTP 400", ERROR_BAD_REQUEST)
        return kannada_guess(texts, model, top_k)

    provider = FakeFullProvider(detect_handler=handler)
    outcomes = await detect(provider, make_items("a", "bad", "b"))
    assert [o.status for o in outcomes] == ["ok", "failed", "ok"]
    assert outcomes[1].error.kind == ERROR_BAD_REQUEST
    assert sorted(call[0] for call in provider.detect_calls) == [["a"], ["a", "bad", "b"], ["b"], ["bad"]]


@pytest.mark.parametrize("kind", [ERROR_SERVICE, ERROR_AUTH, ERROR_QUOTA])
async def test_a_detection_outage_raises_with_one_call(kind):
    provider = FakeFullProvider(detect_handler=detect_failing(kind))
    with pytest.raises(ProviderError) as err:
        await detect(provider, make_items("a", "b", "c"))
    assert err.value.kind == kind
    assert len(provider.detect_calls) == 1


async def test_a_single_text_rejected_by_detection_is_not_an_outage():
    outcomes = await detect(FakeFullProvider(detect_handler=detect_failing(ERROR_BAD_REQUEST)), make_items("a"))
    assert outcomes[0].status == "failed" and outcomes[0].error.kind == ERROR_BAD_REQUEST


@pytest.mark.parametrize("answer", [None, "kn", [None], [["kn"]], [[("kn", 0.9)]], [[Prediction("kn", None, 0.9), "kn"]], {"kn": 0.9}])
async def test_a_detection_answer_that_breaks_the_contract_fails_the_chunk_as_a_service_error(answer):
    def handler(texts, model, top_k):
        return answer if "bad" in texts else kannada_guess(texts, model, top_k)

    outcomes = await detect(FakeFullProvider(detect_handler=handler, detect_batch_size=1), make_items("bad", "a"))
    assert [o.status for o in outcomes] == ["failed", "ok"]
    assert (outcomes[0].error.kind, outcomes[0].error.message) == (ERROR_SERVICE, "provider returned an unexpected answer")


async def test_a_detection_answer_with_the_wrong_number_of_lists_is_a_service_failure():
    with pytest.raises(ProviderError, match="asked for 2 outputs, got 1"):
        await detect(FakeFullProvider(detect_handler=lambda texts, model, top_k: [[Prediction("kn", None, 0.9)]]), make_items("a", "b"))
    with pytest.raises(ProviderError, match="asked for 1 outputs, got 2"):
        await detect(FakeFullProvider(detect_handler=lambda texts, model, top_k: [[Prediction("kn", None, 0.9)]] * 2), make_items("a"))


async def test_an_unexpected_exception_of_the_detector_fails_its_chunk_without_its_message():
    def handler(texts, model, top_k):
        raise RuntimeError(f"cannot detect {texts[0]}")

    with pytest.raises(ProviderError) as err:
        await detect(FakeFullProvider(detect_handler=handler), make_items("secret-text"))
    assert err.value.message == "provider call failed" and "secret-text" not in str(err.value)


async def test_the_detection_chunks_follow_detect_batch_size_and_keep_the_order():
    provider = FakeFullProvider(detect_batch_size=2, batch_size=100)     # translation batch size is not used
    outcomes = await detect(provider, make_items(*"abcde"))
    assert sorted(len(call[0]) for call in provider.detect_calls) == [1, 2, 2]
    assert [o.id for o in outcomes] == ["i0", "i1", "i2", "i3", "i4"] and all(o.status == "ok" for o in outcomes)


async def test_a_detector_that_takes_one_text_per_call_runs_the_calls_together_within_the_limit():
    provider = FakeFullProvider(detect_batch_size=1, delay=0.02)
    outcomes = await detect(provider, make_items(*"abcdefgh"), MAX_CONCURRENT_PROVIDER_CALLS=3)
    assert len(provider.detect_calls) == 8 and all(o.status == "ok" for o in outcomes)
    assert 1 < provider.peak <= 3


async def test_detection_shares_the_limiter_of_its_provider():
    provider = FakeFullProvider(detect_batch_size=1, delay=0.02)
    limiter = asyncio.Semaphore(2)
    await asyncio.gather(detect(provider, make_items(*"abcd"), limiter=limiter), detect(provider, make_items(*"efgh"), limiter=limiter))
    assert provider.peak == 2


async def test_a_detection_request_where_every_call_hit_the_deadline_is_a_service_failure():
    with pytest.raises(ProviderError) as err:
        await detect(FakeFullProvider(delay=5.0), make_items("a"), REQUEST_TIMEOUT_SECONDS=0.1)
    assert (err.value.kind, err.value.message) == (ERROR_SERVICE, "request timeout")


async def test_detection_items_finished_before_the_deadline_keep_their_result():
    class Slow(FakeFullProvider):
        async def detect(self, texts, model, top_k):
            if texts == ["slow"]:
                await asyncio.sleep(5.0)
            return await super().detect(texts, model, top_k)

    outcomes = await detect(Slow(detect_batch_size=1), make_items("fast", "slow"), REQUEST_TIMEOUT_SECONDS=0.2)
    assert [o.status for o in outcomes] == ["ok", "failed"]
    assert outcomes[1].error.message == "request timeout"


# ======================================================================================================= transliterate-translate
async def roman(provider, items, *, limiter: asyncio.Semaphore | None = None, **settings) -> list[ItemOutcome]:
    if "REQUEST_TIMEOUT_SECONDS" in settings:
        settings.setdefault("BHASHINI_TIMEOUT_SECONDS", settings["REQUEST_TIMEOUT_SECONDS"])
        settings.setdefault("GOOGLE_TIMEOUT_SECONDS", settings["REQUEST_TIMEOUT_SECONDS"])
    configured = make_settings(**settings)
    limiter = limiter if limiter is not None else asyncio.Semaphore(configured.MAX_CONCURRENT_PROVIDER_CALLS)
    return await execute_transliterate_translate(provider=provider, translation_model="m1", transliteration_model="x1", source="kn",
                                                 target="en", items=items, settings=configured, limiter=limiter)


def two_step_failing(kind: str, message: str = "HTTP 500"):
    def handler(texts):
        raise ProviderError(message, kind)
    return handler


async def test_transliterate_translate_returns_the_translation_and_the_spelling_in_order_with_one_call():
    provider = FakeFullProvider()
    outcomes = await roman(provider, make_items("a", "b"))
    assert [(o.id, o.status, o.text, o.transliterated_text, o.error) for o in outcomes] == [
        ("i0", "ok", "EN:a", "NATIVE:a", None), ("i1", "ok", "EN:b", "NATIVE:b", None)]
    assert provider.two_step_calls == [(["a", "b"], "kn", "en", "m1", "x1")]


async def test_transliterate_translate_with_no_items_makes_no_call():
    provider = FakeFullProvider()
    assert await roman(provider, []) == []
    assert provider.two_step_calls == []


async def test_transliterate_translate_strips_both_texts():
    provider = FakeFullProvider(two_step_handler=lambda texts: [TwoStepText("  native  ", "\n english \t") for _ in texts])
    (outcome,) = await roman(provider, make_items("a"))
    assert (outcome.text, outcome.transliterated_text) == ("english", "native")


async def test_a_text_over_the_limit_fails_transliterate_translate_without_a_call():
    provider = FakeFullProvider()
    outcomes = await roman(provider, make_items("ok", "y" * 11), MAX_TEXT_CHARS=10)
    assert [o.status for o in outcomes] == ["ok", "failed"]
    assert outcomes[1].error.kind == ERROR_BAD_REQUEST and outcomes[1].error.message == "text is longer than 10 characters"
    assert outcomes[1].transliterated_text is None
    assert provider.two_step_calls == [(["ok"], "kn", "en", "m1", "x1")]


async def test_a_rejected_transliterate_translate_batch_is_retried_one_by_one():
    def handler(texts):
        if "bad" in texts:
            raise ProviderError("HTTP 400", ERROR_BAD_REQUEST)
        return two_steps(texts)

    provider = FakeFullProvider(two_step_handler=handler)
    outcomes = await roman(provider, make_items("a", "bad", "b"))
    assert [o.status for o in outcomes] == ["ok", "failed", "ok"]
    assert [outcomes[0].transliterated_text, outcomes[2].text] == ["NATIVE:a", "EN:b"]
    assert sorted(call[0] for call in provider.two_step_calls) == [["a"], ["a", "bad", "b"], ["b"], ["bad"]]


@pytest.mark.parametrize("kind", [ERROR_SERVICE, ERROR_AUTH, ERROR_QUOTA])
async def test_a_transliterate_translate_outage_raises_with_one_call(kind):
    provider = FakeFullProvider(two_step_handler=two_step_failing(kind))
    with pytest.raises(ProviderError) as err:
        await roman(provider, make_items("a", "b"))
    assert err.value.kind == kind and len(provider.two_step_calls) == 1


@pytest.mark.parametrize("answer", [
    None, "EN", ["EN"], [("n", "e")], [{"transliterated": "n", "translated": "e"}], [None],
    [TwoStepText(1, "e")], [TwoStepText("n", None)], [TwoStepText(b"n", "e")],
])
async def test_a_transliterate_translate_answer_that_breaks_the_contract_fails_the_chunk_as_a_service_error(answer):
    def handler(texts):
        return answer if "bad" in texts else two_steps(texts)

    outcomes = await roman(FakeFullProvider(two_step_handler=handler, batch_size=1), make_items("bad", "a"))
    assert [o.status for o in outcomes] == ["failed", "ok"]
    assert (outcomes[0].error.kind, outcomes[0].error.message) == (ERROR_SERVICE, "provider returned an unexpected answer")


async def test_a_transliterate_translate_answer_with_the_wrong_count_is_a_service_failure():
    with pytest.raises(ProviderError, match="asked for 2 outputs, got 1"):
        await roman(FakeFullProvider(two_step_handler=lambda texts: [TwoStepText("n", "e")]), make_items("a", "b"))
    with pytest.raises(ProviderError, match="asked for 1 outputs, got 3"):
        await roman(FakeFullProvider(two_step_handler=lambda texts: [TwoStepText("n", "e")] * 3), make_items("a"))


@pytest.mark.parametrize("step, message", [
    (TwoStepText("native", ""), "provider returned an empty text"),
    (TwoStepText("native", "   "), "provider returned an empty text"),
    (TwoStepText("", "english"), "provider returned an empty text"),
    (TwoStepText(" \n", "english"), "provider returned an empty text"),
    (TwoStepText("native", "bad \ud800 half"), "provider returned a text that is not valid Unicode"),
    (TwoStepText("bad \ud800 half", "english"), "provider returned a text that is not valid Unicode"),
])
async def test_an_empty_or_broken_text_in_either_step_fails_that_item_only(step, message):
    def handler(texts):
        return [step if text == "bad" else TwoStepText(f"N:{text}", f"E:{text}") for text in texts]

    outcomes = await roman(FakeFullProvider(two_step_handler=handler), make_items("a", "bad", "b"))
    assert [o.status for o in outcomes] == ["ok", "failed", "ok"]
    assert (outcomes[1].error.kind, outcomes[1].error.message) == (ERROR_SERVICE, message)
    assert outcomes[1].text is None and outcomes[1].transliterated_text is None       # nothing half done is returned
    assert outcomes[0].transliterated_text.encode("utf-8")


async def test_an_unexpected_exception_of_transliterate_translate_is_not_returned():
    def handler(texts):
        raise RuntimeError(f"cannot do {texts[0]}")

    with pytest.raises(ProviderError) as err:
        await roman(FakeFullProvider(two_step_handler=handler), make_items("secret-text"))
    assert err.value.message == "provider call failed" and "secret-text" not in str(err.value)


async def test_transliterate_translate_chunks_follow_the_batch_size_and_character_limit():
    provider = FakeFullProvider(batch_size=2, max_chars=4)
    outcomes = await roman(provider, make_items("aa", "bb", "cc", "ddd", "e"))
    assert [call[0] for call in sorted(provider.two_step_calls)] == [["aa", "bb"], ["cc"], ["ddd", "e"]]
    assert [o.id for o in outcomes] == ["i0", "i1", "i2", "i3", "i4"]


async def test_transliterate_translate_calls_run_together_within_the_limit_and_the_shared_limiter():
    provider = FakeFullProvider(batch_size=1, delay=0.02)
    outcomes = await roman(provider, make_items(*"abcdefgh"), MAX_CONCURRENT_PROVIDER_CALLS=3)
    assert len(provider.two_step_calls) == 8 and all(o.status == "ok" for o in outcomes)
    assert 1 < provider.peak <= 3
    provider = FakeFullProvider(batch_size=1, delay=0.02)
    limiter = asyncio.Semaphore(2)
    await asyncio.gather(roman(provider, make_items(*"abcd"), limiter=limiter), roman(provider, make_items(*"efgh"), limiter=limiter))
    assert provider.peak == 2


async def test_a_transliterate_translate_request_where_every_call_hit_the_deadline_is_a_service_failure():
    with pytest.raises(ProviderError) as err:
        await roman(FakeFullProvider(delay=5.0), make_items("a"), REQUEST_TIMEOUT_SECONDS=0.1)
    assert (err.value.kind, err.value.message) == (ERROR_SERVICE, "request timeout")


async def test_transliterate_translate_items_finished_before_the_deadline_keep_their_result():
    class Slow(FakeFullProvider):
        async def transliterate_translate(self, texts, source, target, translation_model, transliteration_model):
            if texts == ["slow"]:
                await asyncio.sleep(5.0)
            return await super().transliterate_translate(texts, source, target, translation_model, transliteration_model)

    outcomes = await roman(Slow(batch_size=1), make_items("fast", "slow"), REQUEST_TIMEOUT_SECONDS=0.2)
    assert [o.status for o in outcomes] == ["ok", "failed"]
    assert outcomes[1].error.message == "request timeout" and outcomes[0].transliterated_text == "NATIVE:fast"


async def test_detection_drops_a_guess_with_a_lone_surrogate_and_keeps_the_others():
    provider = FakeFullProvider(detect_handler=guesses_for(Prediction("\ud800", "Knda", 0.9), Prediction("kn", "\ud800", 0.8),
                                                           Prediction("hi", "Deva", 0.5)))
    (outcome,) = await detect(provider, make_items("a"), top_k=3)
    assert outcome.status == "ok" and outcome.predictions == (Prediction("hi", "Deva", 0.5),)


async def test_detection_with_only_unencodable_guesses_fails_that_item():
    provider = FakeFullProvider(detect_handler=guesses_for(Prediction("\ud800", None, 0.9)))
    (outcome,) = await detect(provider, make_items("a"))
    assert outcome.status == "failed" and outcome.error is not None and outcome.error.kind == ERROR_SERVICE
