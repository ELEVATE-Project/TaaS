"""
POST /v1/transliterate-translate: Romanized text (a language written in Latin letters) to another language, through the language's own
script, in one call. 'nanage shikshaka aagabeku' (Kannada) becomes 'ನನಗೆ ಶಿಕ್ಷಕ ಆಗಬೇಕು' and then 'I want to be a teacher.'

It is its own endpoint because it needs a provider that can do both steps: Bhashini can (one pipeline call), Google has no
transliteration and is refused with a clear message. The glossary is matched against the native-script text, where its entries live.
"""
from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Request

from translation_service.api.translate import _apply_glossary, _item_result, _provider_failure, _reject
from translation_service.auth import AuthContext, get_auth_context
from translation_service.config import Settings
from translation_service.core import ItemOutcome, execute_transliterate_translate
from translation_service.errors import ProviderError
from translation_service.log import bind_context
from translation_service.providers.base import Provider, Task, TransliterateTranslator
from translation_service.providers.registry import ProviderRegistry
from translation_service.schemas import (
    GlossaryReport,
    TransliterateTranslateItemResult,
    TransliterateTranslateRequest,
    TransliterateTranslateResponse,
    Usage,
)
from translation_service.tracing import summary_of

router = APIRouter()


def _resolve(request: Request, body: TransliterateTranslateRequest) -> tuple[Provider, str, str, str]:
    """(provider, provider name, translation model, transliteration model), checked against the deployment."""
    settings: Settings = request.app.state.settings
    registry: ProviderRegistry = request.app.state.registry
    summary = summary_of(request)
    name, model, spelling_model = body.provider, body.model, body.transliteration_model
    if name is None or model is None or spelling_model is None:
        translation_default, transliteration_default = settings.default_for("translation"), settings.default_for("transliteration")
        if translation_default is None or transliteration_default is None:
            raise _reject(summary, "provider, model and transliteration_model are required "
                                   "(no default is configured for both translation and transliteration)")
        if translation_default[0] != transliteration_default[0]:
            raise _reject(summary, "the default translation and transliteration providers differ: "
                                   "name provider, model and transliteration_model in the request")
        name, model, spelling_model = translation_default[0], translation_default[1], transliteration_default[1]
    summary.provider, summary.model = name, model

    try:
        provider = registry.get(name)
    except KeyError:
        raise _reject(summary, f"provider '{name}' is not enabled") from None
    if not isinstance(provider, TransliterateTranslator):
        raise _reject(summary, f"provider '{name}' cannot transliterate and translate in one call "
                               f"(it has no transliteration); use bhashini")
    if model not in provider.models(Task.TRANSLATE):
        raise _reject(summary, f"model '{model}' is not allowed for translation on {name}")
    if spelling_model not in provider.models(Task.TRANSLITERATE):
        raise _reject(summary, f"model '{spelling_model}' is not allowed for transliteration on {name}")
    if not provider.supports(Task.TRANSLITERATE, "en", body.source_language, spelling_model):
        raise _reject(summary, f"language {body.source_language} is not supported by transliteration model '{spelling_model}' on {name} "
                               f"(it must spell English letters in that language's script)")
    if not provider.supports(Task.TRANSLATE, body.source_language, body.target_language, model):
        raise _reject(summary, f"language pair {body.source_language} -> {body.target_language} is not supported "
                               f"by model '{model}' on {name} for translation")
    if len(body.items) > settings.MAX_ITEMS_PER_REQUEST:
        raise _reject(summary, f"too many items: {len(body.items)} (the maximum is {settings.MAX_ITEMS_PER_REQUEST})")
    return provider, name, model, spelling_model


def _result(outcome: ItemOutcome) -> TransliterateTranslateItemResult:
    base = _item_result(outcome)
    return TransliterateTranslateItemResult(**base.model_dump(), transliterated_text=outcome.transliterated_text)


@router.post("/v1/transliterate-translate", response_model=TransliterateTranslateResponse, response_model_exclude_none=True)
async def transliterate_translate(
    request: Request, body: TransliterateTranslateRequest, auth: Annotated[AuthContext, Depends(get_auth_context)],
) -> TransliterateTranslateResponse:
    summary = summary_of(request)
    summary.tenant_id, summary.service_id = auth.tenant_id, str(auth.service_id)
    summary.source_language, summary.target_language = body.source_language, body.target_language
    summary.items = len(body.items)
    summary.chars = sum(len(item.text) for item in body.items)
    if body.trace is not None and body.trace.caller_trace_id is not None:
        summary.caller_trace_id = body.trace.caller_trace_id
        bind_context(caller_trace_id=body.trace.caller_trace_id)

    provider, name, model, spelling_model = _resolve(request, body)
    if body.options.glossary != "off" and body.target_language != "en":
        raise _reject(summary, "options.glossary applies only when target_language is 'en'")
    settings: Settings = request.app.state.settings
    try:
        outcomes = await execute_transliterate_translate(
            provider=provider, translation_model=model, transliteration_model=spelling_model, source=body.source_language,
            target=body.target_language, items=body.items, settings=settings, limiter=request.app.state.provider_limiters[name])
    except ProviderError as exc:
        summary.error_kind, summary.failed_items = exc.kind, len(body.items)
        raise _provider_failure(name, exc) from None

    results = [_result(outcome) for outcome in outcomes]
    report = GlossaryReport()
    if body.options.glossary != "off":
        # the entries are written in the language's own script: they are matched against the spelling, not the Latin letters
        spelled = {outcome.id: outcome.transliterated_text for outcome in outcomes}
        glossary_items = [item if spelled.get(item.id) is None else item.model_copy(update={"text": spelled[item.id]})
                          for item in body.items]
        glossary_body = body.model_copy(update={"items": glossary_items})
        report = await _apply_glossary(request, auth, glossary_body, outcomes, results)

    failed = sum(1 for result in results if result.status == "failed")
    summary.failed_items = failed
    return TransliterateTranslateResponse(
        request_id=request.state.request_id, provider=name, model=model, transliteration_model=spelling_model,
        source_language=body.source_language, target_language=body.target_language, results=results,
        usage=Usage(items=len(body.items), chars=summary.chars, failed=failed), glossary=report)
