"""Providers of this deployment, built from the settings."""
from __future__ import annotations

from typing import Any

from translation_service.config import Settings
from translation_service.errors import ProviderError
from translation_service.providers.base import Detector, Provider, Task, TransliterateTranslator
from translation_service.providers.bhashini import BhashiniProvider
from translation_service.providers.languages import languages_of


class ProviderRegistry:
    def __init__(self, providers: dict[str, Provider]):
        self._providers = dict(providers)

    @property
    def names(self) -> tuple[str, ...]:
        return tuple(self._providers)

    def get(self, name: str) -> Provider:
        """KeyError when the provider is not enabled in this deployment."""
        return self._providers[name]

    def describe(self) -> list[dict[str, Any]]:
        """What each enabled provider offers, as plain dicts: its name and, per task ('translation', 'transliteration') that has
        at least one allowed model, the models with their language codes (None when the provider does not list them). 'detection' is
        listed the same way for a provider that detects languages (its models have no language list). `transliterate_translate` says
        whether the provider can do Romanized text to another language in one call and has a model of each task for it."""
        described: list[dict[str, Any]] = []
        for name, provider in self._providers.items():
            tasks: dict[str, list[dict[str, Any]]] = {}
            for task in Task:
                models = provider.models(task)
                if len(models) == 0:
                    continue
                tasks[task.models_key] = [{"model": model, "languages": _languages(provider, task, model)} for model in models]
            if isinstance(provider, Detector) and len(provider.detection_models()) > 0:
                tasks["detection"] = [{"model": model, "languages": None} for model in provider.detection_models()]
            combined = (isinstance(provider, TransliterateTranslator) and "translation" in tasks and "transliteration" in tasks)
            described.append({"name": name, "tasks": tasks, "transliterate_translate": combined})
        return described

    async def aclose(self) -> None:
        for provider in self._providers.values():
            await provider.aclose()


def _languages(provider: Provider, task: Task, model: str) -> list[str] | None:
    codes = provider.languages(task, model)
    return None if codes is None else list(codes)


def _check_bhashini_models(settings: Settings) -> None:
    """Every allowed Bhashini model needs a language entry: without it the service could neither validate a pair nor tell callers what
    the model speaks, so a model the table does not know is a configuration error at startup."""
    for task in Task:
        for model in settings.models_for("bhashini", task.models_key):
            if languages_of(model) is None:
                raise ValueError(
                    f"Bhashini model {model!r} (BHASHINI_{task.models_key.upper()}_MODELS) has no language table in "
                    f"providers/languages.py; add its languages there or remove it from the allow-list")


def build_registry(settings: Settings) -> ProviderRegistry:
    """One provider instance per name in settings.allowed_providers. Google is imported only when it is allowed, so a deployment
    without it never loads the Google libraries. A provider that cannot start (for example an unreadable key file) stops the service
    here with a message that names it."""
    providers: dict[str, Provider] = {}
    for name in settings.allowed_providers:
        try:
            providers[name] = _build_provider(name, settings)
        except ProviderError as exc:
            raise ValueError(f"provider {name!r} could not start: {exc.message}") from None
    return ProviderRegistry(providers)


def _build_provider(name: str, settings: Settings) -> Provider:
    if name == "bhashini":
        _check_bhashini_models(settings)
        return BhashiniProvider(settings)
    if name == "google":
        from translation_service.providers.google import GoogleProvider
        return GoogleProvider(settings)
    raise ValueError(f"unknown provider {name!r}")
