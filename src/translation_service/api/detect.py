"""
POST /v1/detect-language: which language each text is written in, with a confidence per guess.

The answer is a guess, and the models do not agree with each other: see docs/providers.md. A caller that needs certainty should read
`confidence`, ask for more than one guess with `top_k`, and send low-confidence texts to a person.
"""
from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Request

from translation_service.api.translate import _provider_failure, _reject
from translation_service.auth import AuthContext, get_auth_context
from translation_service.config import Settings
from translation_service.core import ItemOutcome, execute_detection
from translation_service.errors import ProviderError
from translation_service.log import bind_context
from translation_service.providers.base import Detector
from translation_service.providers.registry import ProviderRegistry
from translation_service.schemas import (
    DetectedLanguage,
    DetectionItemResult,
    DetectLanguageRequest,
    DetectLanguageResponse,
    Usage,
)
from translation_service.tracing import summary_of

router = APIRouter()


def _resolve(request: Request, body: DetectLanguageRequest) -> tuple[Detector, str, str]:
    settings: Settings = request.app.state.settings
    registry: ProviderRegistry = request.app.state.registry
    summary = summary_of(request)
    name, model = body.provider, body.model
    if name is None or model is None:
        default = settings.default_for("detection")
        if default is None:
            raise _reject(summary, "provider and model are required (no default is configured for detection)")
        name, model = default
    summary.provider, summary.model = name, model
    try:
        provider = registry.get(name)
    except KeyError:
        raise _reject(summary, f"provider '{name}' is not enabled") from None
    if not isinstance(provider, Detector) or len(provider.detection_models()) == 0:
        raise _reject(summary, f"provider '{name}' does not offer language detection")
    if model not in provider.detection_models():
        raise _reject(summary, f"model '{model}' is not allowed for detection on {name}")
    if len(body.items) > settings.MAX_ITEMS_PER_REQUEST:
        raise _reject(summary, f"too many items: {len(body.items)} (the maximum is {settings.MAX_ITEMS_PER_REQUEST})")
    return provider, name, model


def _result(outcome: ItemOutcome) -> DetectionItemResult:
    if outcome.status == "failed" or outcome.predictions is None:
        return DetectionItemResult(id=outcome.id, status="failed", error=outcome.error)
    return DetectionItemResult(id=outcome.id, status="ok", predictions=[
        DetectedLanguage(language=guess.language, script=guess.script, confidence=guess.confidence) for guess in outcome.predictions])


@router.post("/v1/detect-language", response_model=DetectLanguageResponse, response_model_exclude_none=True)
async def detect_language(
    request: Request, body: DetectLanguageRequest, auth: Annotated[AuthContext, Depends(get_auth_context)],
) -> DetectLanguageResponse:
    summary = summary_of(request)
    summary.tenant_id, summary.service_id = auth.tenant_id, str(auth.service_id)
    summary.items = len(body.items)
    summary.chars = sum(len(item.text) for item in body.items)
    if body.trace is not None and body.trace.caller_trace_id is not None:
        summary.caller_trace_id = body.trace.caller_trace_id
        bind_context(caller_trace_id=body.trace.caller_trace_id)

    provider, name, model = _resolve(request, body)
    settings: Settings = request.app.state.settings
    try:
        outcomes = await execute_detection(provider=provider, model=model, top_k=body.top_k, items=body.items, settings=settings,
                                           limiter=request.app.state.provider_limiters[name])
    except ProviderError as exc:
        summary.error_kind, summary.failed_items = exc.kind, len(body.items)
        raise _provider_failure(name, exc) from None

    results = [_result(outcome) for outcome in outcomes]
    failed = sum(1 for result in results if result.status == "failed")
    summary.failed_items = failed
    return DetectLanguageResponse(request_id=request.state.request_id, provider=name, model=model, results=results,
                                  usage=Usage(items=len(body.items), chars=summary.chars, failed=failed))
