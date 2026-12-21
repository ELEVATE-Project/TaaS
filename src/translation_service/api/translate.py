"""Routes of the public API: translate, transliterate and the description of what this deployment offers."""
from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.exc import SQLAlchemyError

from translation_service.auth import AuthContext, get_auth_context
from translation_service.config import Settings
from translation_service.core import ItemOutcome, execute_task
from translation_service.errors import (
    ERROR_BAD_REQUEST,
    ERROR_QUOTA,
    ERROR_SERVICE,
    ProviderError,
    no_provider_available,
    provider_unavailable,
    unprocessable,
)
from translation_service.glossary.apply import GlossaryInput, GlossaryOutcome
from translation_service.log import bind_context, get_logger
from translation_service.providers.base import Provider, Task
from translation_service.providers.registry import ProviderRegistry
from translation_service.schemas import (
    GlossaryReport,
    ItemResult,
    ProviderSelection,
    StrictModel,
    TaskResponse,
    TranslateRequest,
    TransliterateRequest,
    TransliterateTranslateRequest,
    Usage,
)
from translation_service.tracing import RequestSummary, summary_of

logger = get_logger(__name__)
router = APIRouter()


# ---------------------------------------------------------------------------------------------------------- GET /v1/providers
class ModelInfo(StrictModel):
    model: str
    languages: list[str] | None = None          # None: the provider does not list the codes of this model


class ProviderInfo(StrictModel):
    name: str
    tasks: dict[str, list[ModelInfo]]           # 'translation' / 'transliteration' / 'detection' -> the allowed models
    transliterate_translate: bool = False       # can serve POST /v1/transliterate-translate


class Defaults(StrictModel):
    translation: ProviderSelection | None = None
    transliteration: ProviderSelection | None = None
    detection: ProviderSelection | None = None


class Limits(StrictModel):
    max_items_per_request: int
    max_text_chars: int
    max_request_bytes: int
    enable_compare: bool


class ProvidersResponse(StrictModel):
    providers: list[ProviderInfo]
    defaults: Defaults
    limits: Limits


# ------------------------------------------------------------------------------------------------------------------- helpers
def _default_selection(settings: Settings, task: Task) -> ProviderSelection | None:
    default = settings.default_for(task.models_key)
    return None if default is None else ProviderSelection(provider=default[0], model=default[1])


def _default_detection(settings: Settings) -> ProviderSelection | None:
    default = settings.default_for("detection")
    return None if default is None else ProviderSelection(provider=default[0], model=default[1])


def _reject(summary: RequestSummary, detail: str) -> HTTPException:
    """A request the service will not run: the summary records the kind, the caller gets the 422 with the reason."""
    summary.error_kind = ERROR_BAD_REQUEST
    return unprocessable(detail)


def _resolve(request: Request, body: TranslateRequest | TransliterateRequest, task: Task) -> tuple[Provider, str, str]:
    """The (provider, provider name, model) a request asks for, checked against the deployment: the name against the registry, the
    model against the provider's allow-list and the language pair against the model's languages."""
    settings: Settings = request.app.state.settings
    registry: ProviderRegistry = request.app.state.registry
    summary = summary_of(request)
    name, model = body.provider, body.model
    if name is None or model is None:
        default = settings.default_for(task.models_key)
        if default is None:
            raise _reject(summary, f"provider and model are required (no default is configured for {task.models_key})")
        name, model = default
    summary.provider, summary.model = name, model

    try:
        provider = registry.get(name)
    except KeyError:
        raise _reject(summary, f"provider '{name}' is not enabled") from None
    if model not in provider.models(task):
        raise _reject(summary, f"model '{model}' is not allowed for {task.models_key} on {name}")
    if not provider.supports(task, body.source_language, body.target_language, model):
        raise _reject(summary, f"language pair {body.source_language} -> {body.target_language} is not supported "
                               f"by model '{model}' on {name} for {task.models_key}")
    if len(body.items) > settings.MAX_ITEMS_PER_REQUEST:
        raise _reject(summary, f"too many items: {len(body.items)} (the maximum is {settings.MAX_ITEMS_PER_REQUEST})")
    return provider, name, model


def _provider_failure(name: str, exc: ProviderError) -> HTTPException:
    """502 when the provider failed or refused our credentials, 503 when it is out of quota (nothing is available right now)."""
    detail = f"provider '{name}' is unavailable: {exc.message}"
    if exc.kind == ERROR_QUOTA:
        return no_provider_available(detail)
    return provider_unavailable(detail)


def _item_result(outcome: ItemOutcome) -> ItemResult:
    return ItemResult(id=outcome.id, status="failed" if outcome.status == "failed" else "ok", text=outcome.text, error=outcome.error)


async def _apply_glossary(request: Request, auth: AuthContext, body: TranslateRequest | TransliterateTranslateRequest,
                          outcomes: list[ItemOutcome], results: list[ItemResult]) -> GlossaryReport:
    """Hands the items that translated to the glossary once and merges its answer into their results. Failed items are not sent."""
    sources = {item.id: item.text for item in body.items}
    inputs = [GlossaryInput(id=o.id, source_text=sources[o.id], output_text=o.text) for o in outcomes
              if o.status == "ok" and o.text is not None]
    if len(inputs) == 0:
        return GlossaryReport()
    applier = request.app.state.glossary_applier
    try:
        outcome: GlossaryOutcome = await applier.apply(
            tenant_id=auth.tenant_id, mode=body.options.glossary, source_language=body.source_language, items=inputs)
    except (SQLAlchemyError, ConnectionError, TimeoutError) as exc:      # an unreachable database surfaces as an OS error through asyncpg
        # The caller asked for the glossary: returning the uncorrected text as if nothing was wrong would hide the outage.
        summary_of(request).error_kind = ERROR_SERVICE
        logger.error("glossary_unavailable", error_class=type(exc).__name__)
        raise no_provider_available("The glossary is unavailable; retry, or send the request with options.glossary 'off'.") from None
    applied = flagged = 0
    for result in results:
        changed = outcome.results.get(result.id)
        if result.status == "failed" or changed is None:
            continue
        result.text, result.status, result.corrected, result.glossary = changed.text, changed.status, changed.corrected, changed.actions
        applied += 1 if changed.corrected else 0
        flagged += 1 if changed.status == "needs_review" else 0
    return GlossaryReport(version=outcome.version, applied=applied, flagged=flagged)


async def _run(request: Request, auth: AuthContext, body: TranslateRequest | TransliterateRequest, task: Task) -> TaskResponse:
    summary = summary_of(request)
    summary.tenant_id, summary.service_id = auth.tenant_id, str(auth.service_id)
    summary.source_language, summary.target_language = body.source_language, body.target_language
    summary.items = len(body.items)
    summary.chars = sum(len(item.text) for item in body.items)
    if body.trace is not None and body.trace.caller_trace_id is not None:
        summary.caller_trace_id = body.trace.caller_trace_id    # a body value wins over the X-Request-ID header
        bind_context(caller_trace_id=body.trace.caller_trace_id)

    provider, name, model = _resolve(request, body, task)
    if isinstance(body, TranslateRequest) and body.options.glossary != "off" and body.target_language != "en":
        # the entries' corrected terms are English: applying them to another language would corrupt the output
        raise _reject(summary, "options.glossary applies only when target_language is 'en'")
    settings: Settings = request.app.state.settings
    try:
        outcomes = await execute_task(task, provider=provider, model=model, source=body.source_language,
                                      target=body.target_language, items=body.items, settings=settings,
                                      limiter=request.app.state.provider_limiters[name])
    except ProviderError as exc:
        summary.error_kind, summary.failed_items = exc.kind, len(body.items)
        raise _provider_failure(name, exc) from None

    results = [_item_result(outcome) for outcome in outcomes]
    report = GlossaryReport()
    if isinstance(body, TranslateRequest) and body.options.glossary != "off":
        report = await _apply_glossary(request, auth, body, outcomes, results)

    failed = sum(1 for result in results if result.status == "failed")
    summary.failed_items = failed
    return TaskResponse(
        request_id=request.state.request_id, provider=name, model=model,
        source_language=body.source_language, target_language=body.target_language, results=results,
        usage=Usage(items=len(body.items), chars=summary.chars, failed=failed), glossary=report)


# ---------------------------------------------------------------------------------------------------------------------- routes
@router.post("/v1/translate", response_model=TaskResponse, response_model_exclude_none=True)
async def translate(request: Request, body: TranslateRequest, auth: Annotated[AuthContext, Depends(get_auth_context)]) -> TaskResponse:
    return await _run(request, auth, body, Task.TRANSLATE)


@router.post("/v1/transliterate", response_model=TaskResponse, response_model_exclude_none=True)
async def transliterate(
    request: Request, body: TransliterateRequest, auth: Annotated[AuthContext, Depends(get_auth_context)],
) -> TaskResponse:
    return await _run(request, auth, body, Task.TRANSLITERATE)


@router.get("/v1/providers", response_model=ProvidersResponse, dependencies=[Depends(get_auth_context)])
async def providers(request: Request) -> ProvidersResponse:
    settings: Settings = request.app.state.settings
    registry: ProviderRegistry = request.app.state.registry
    return ProvidersResponse(
        providers=[ProviderInfo(**described) for described in registry.describe()],
        defaults=Defaults(translation=_default_selection(settings, Task.TRANSLATE),
                          transliteration=_default_selection(settings, Task.TRANSLITERATE),
                          detection=_default_detection(settings)),
        limits=Limits(max_items_per_request=settings.MAX_ITEMS_PER_REQUEST, max_text_chars=settings.MAX_TEXT_CHARS,
                      max_request_bytes=settings.MAX_REQUEST_BYTES, enable_compare=settings.ENABLE_COMPARE),
    )
