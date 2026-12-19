"""
POST /v1/compare (QA): the same items through two or more (provider, model) targets, side by side.

It is off unless ENABLE_COMPARE is true, and then it does not exist for callers (404), so that a deployment that never compares does not
advertise the route. It never applies the glossary: the point is to see what each model says on its own. A target that is down does
not fail the call; its items come back failed with the error kind and the others still answer.
"""
from __future__ import annotations

import asyncio
from collections.abc import Sequence
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import Field, field_validator, model_validator

from translation_service.auth import AuthContext, get_auth_context
from translation_service.config import Settings
from translation_service.core import ItemOutcome, execute_task
from translation_service.errors import ERROR_BAD_REQUEST, ProviderError, unprocessable
from translation_service.log import bind_context
from translation_service.providers.base import Provider, Task
from translation_service.providers.registry import ProviderRegistry
from translation_service.schemas import Item, ItemError, ProviderSelection, StrictModel, TraceInput, is_language_code
from translation_service.tracing import summary_of

router = APIRouter()

MAX_SUMMARY_MODEL_CHARS = 200


# ---------------------------------------------------------------------------------------------------------------- models
class CompareRequest(StrictModel):
    task: Literal["translate", "transliterate"]
    source_language: str
    target_language: str = "en"
    items: list[Item] = Field(min_length=1)
    targets: list[ProviderSelection] = Field(min_length=2)
    trace: TraceInput | None = None

    @field_validator("source_language", "target_language")
    @classmethod
    def _language(cls, value: str) -> str:
        if not is_language_code(value):
            raise ValueError("must be a language code such as 'kn', 'hi' or 'mni'")
        return value

    @model_validator(mode="after")
    def _unique(self) -> CompareRequest:
        ids = [item.id for item in self.items]
        if len(set(ids)) != len(ids):
            raise ValueError("item ids must be unique within a request")
        pairs = [(target.provider, target.model) for target in self.targets]
        if len(set(pairs)) != len(pairs):
            raise ValueError("targets must be unique (provider, model) pairs")
        return self


class CompareOutput(StrictModel):
    provider: str
    model: str
    status: Literal["ok", "failed"]
    text: str | None = None
    error: ItemError | None = None


class CompareItemResult(StrictModel):
    id: str
    outputs: list[CompareOutput]                # one per target, in the order of the request's targets


class CompareTargetSummary(StrictModel):
    provider: str
    model: str
    failed: int
    ok: int


class CompareResponse(StrictModel):
    request_id: str
    task: Literal["translate", "transliterate"]
    source_language: str
    target_language: str
    results: list[CompareItemResult]
    targets: list[CompareTargetSummary]


# -------------------------------------------------------------------------------------------------------------- helpers
async def require_compare_enabled(request: Request) -> None:
    """First dependency of the route: with compare off the answer is the same 404 as for a path that was never defined, whatever the
    caller sent (even a body that would not validate, or no credentials)."""
    settings: Settings = request.app.state.settings
    if not settings.ENABLE_COMPARE:
        raise HTTPException(status_code=404, detail="Not found.")


def _resolve_targets(request: Request, body: CompareRequest, task: Task) -> list[Provider]:
    """The provider of every target, checked like a normal request is: enabled, model allowed for the task, pair supported. A bad
    target is a 422 that names its index."""
    settings: Settings = request.app.state.settings
    registry: ProviderRegistry = request.app.state.registry
    summary = summary_of(request)

    def reject(detail: str) -> HTTPException:
        summary.error_kind = ERROR_BAD_REQUEST
        return unprocessable(detail)

    if len(body.items) > settings.COMPARE_MAX_ITEMS:
        raise reject(f"too many items: {len(body.items)} (the maximum for compare is {settings.COMPARE_MAX_ITEMS})")
    if len(body.targets) > settings.COMPARE_MAX_TARGETS:
        raise reject(f"too many targets: {len(body.targets)} (the maximum for compare is {settings.COMPARE_MAX_TARGETS})")

    providers: list[Provider] = []
    for index, target in enumerate(body.targets):
        try:
            provider = registry.get(target.provider)
        except KeyError:
            raise reject(f"targets[{index}]: provider '{target.provider}' is not enabled") from None
        if target.model not in provider.models(task):
            raise reject(f"targets[{index}]: model '{target.model}' is not allowed for {task.models_key} on {target.provider}")
        if not provider.supports(task, body.source_language, body.target_language, target.model):
            raise reject(
                f"targets[{index}]: language pair {body.source_language} -> {body.target_language} is not supported by model "
                f"'{target.model}' on {target.provider} for {task.models_key}")
        providers.append(provider)
    return providers


def _all_failed(items: Sequence[Item], exc: ProviderError) -> list[ItemOutcome]:
    """What a target that is down looks like: every item failed with the kind and the (safe) message of the provider error."""
    return [ItemOutcome(id=item.id, status="failed", error=ItemError(kind=exc.kind, message=exc.message)) for item in items]


async def _run_target(task: Task, provider: Provider, target: ProviderSelection, body: CompareRequest,
                      settings: Settings, limiter: asyncio.Semaphore) -> tuple[list[ItemOutcome], ProviderError | None]:
    """The outcomes of one target and, when the whole target was down, the error that made every item fail."""
    try:
        outcomes = await execute_task(task, provider=provider, model=target.model, source=body.source_language,
                                      target=body.target_language, items=body.items, settings=settings, limiter=limiter)
    except ProviderError as exc:
        return _all_failed(body.items, exc), exc
    return outcomes, None


def _output(target: ProviderSelection, outcome: ItemOutcome) -> CompareOutput:
    status = "failed" if outcome.status == "failed" else "ok"
    return CompareOutput(provider=target.provider, model=target.model, status=status, text=outcome.text, error=outcome.error)


# ---------------------------------------------------------------------------------------------------------------- route
@router.post("/v1/compare", response_model=CompareResponse, response_model_exclude_none=True,
             dependencies=[Depends(require_compare_enabled)])
async def compare(request: Request, body: CompareRequest, auth: Annotated[AuthContext, Depends(get_auth_context)]) -> CompareResponse:
    settings: Settings = request.app.state.settings
    task = Task(body.task)

    summary = summary_of(request)
    summary.tenant_id, summary.service_id = auth.tenant_id, str(auth.service_id)
    summary.source_language, summary.target_language = body.source_language, body.target_language
    summary.items = len(body.items)
    summary.chars = sum(len(item.text) for item in body.items)
    if body.trace is not None and body.trace.caller_trace_id is not None:
        summary.caller_trace_id = body.trace.caller_trace_id    # a body value wins over the X-Request-ID header
        bind_context(caller_trace_id=body.trace.caller_trace_id)
    summary.provider = "compare"
    summary.model = ",".join(f"{target.provider}/{target.model}" for target in body.targets)[:MAX_SUMMARY_MODEL_CHARS]

    providers = _resolve_targets(request, body, task)
    limiters = request.app.state.provider_limiters
    runs = await asyncio.gather(*(
        _run_target(task, provider, target, body, settings, limiters[target.provider])
        for provider, target in zip(providers, body.targets, strict=True)))
    per_target = [outcomes for outcomes, _ in runs]
    outages = [exc for _, exc in runs if exc is not None]

    results = [
        CompareItemResult(
            id=item.id, outputs=[_output(target, outcomes[position]) for target, outcomes in zip(body.targets, per_target, strict=True)])
        for position, item in enumerate(body.items)
    ]
    summaries = []
    for target, outcomes in zip(body.targets, per_target, strict=True):
        failed = sum(1 for outcome in outcomes if outcome.status == "failed")
        summaries.append(CompareTargetSummary(provider=target.provider, model=target.model, failed=failed, ok=len(outcomes) - failed))

    summary.failed_items = sum(entry.failed for entry in summaries)
    if len(outages) == len(body.targets):
        summary.error_kind = outages[0].kind          # every target was down: the log shows it even though the answer is 200
    return CompareResponse(request_id=request.state.request_id, task=body.task, source_language=body.source_language,
                           target_language=body.target_language, results=results, targets=summaries)
