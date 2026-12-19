"""build_registry: which providers it builds, lazy Google, and the fail-fast checks."""
from __future__ import annotations

import sys
import types

import pytest

from tests.conftest import make_settings
from tests.helpers_core import FakeProvider
from translation_service.errors import ERROR_AUTH, ProviderError
from translation_service.providers.bhashini import BhashiniProvider
from translation_service.providers.registry import ProviderRegistry, build_registry

GOOGLE_MODULE = "translation_service.providers.google"


def test_only_bhashini_is_built_by_default():
    registry = build_registry(make_settings())
    assert registry.names == ("bhashini",)
    assert isinstance(registry.get("bhashini"), BhashiniProvider)


def test_a_provider_that_is_not_enabled_is_a_key_error():
    with pytest.raises(KeyError):
        build_registry(make_settings()).get("google")


def test_google_is_not_imported_when_it_is_not_allowed(monkeypatch):
    monkeypatch.setitem(sys.modules, GOOGLE_MODULE, None)       # an import of it would now raise ImportError
    assert build_registry(make_settings(ALLOWED_PROVIDERS="bhashini")).names == ("bhashini",)


def test_google_is_built_through_its_module_when_it_is_allowed(monkeypatch, tmp_path):
    key = tmp_path / "key.json"
    key.write_text("{}")
    created = []

    class StubGoogle(FakeProvider):
        def __init__(self, settings):
            super().__init__(name="google")
            created.append(settings)

    stub = types.ModuleType(GOOGLE_MODULE)
    stub.GoogleProvider = StubGoogle
    monkeypatch.setitem(sys.modules, GOOGLE_MODULE, stub)
    settings = make_settings(ALLOWED_PROVIDERS="bhashini,google", GOOGLE_PROJECT_ID="p", GOOGLE_APPLICATION_CREDENTIALS=str(key))
    registry = build_registry(settings)
    assert registry.names == ("bhashini", "google")
    assert created == [settings]
    assert isinstance(registry.get("google"), StubGoogle)


def test_only_google_can_be_allowed_without_a_bhashini_token(monkeypatch, tmp_path):
    key = tmp_path / "key.json"
    key.write_text("{}")
    stub = types.ModuleType(GOOGLE_MODULE)
    stub.GoogleProvider = lambda settings: FakeProvider(name="google")
    monkeypatch.setitem(sys.modules, GOOGLE_MODULE, stub)
    settings = make_settings(ALLOWED_PROVIDERS="google", BHASHINI_TOKEN="", GOOGLE_PROJECT_ID="p", GOOGLE_APPLICATION_CREDENTIALS=str(key))
    assert build_registry(settings).names == ("google",)


@pytest.mark.parametrize("variable", ["BHASHINI_TRANSLATION_MODELS", "BHASHINI_TRANSLITERATION_MODELS"])
def test_a_model_without_a_language_table_stops_the_startup(variable):
    settings = make_settings(**{variable: "bhashini/iiith/nmt-all,vendor/new-model"})
    with pytest.raises(ValueError, match="vendor/new-model") as err:
        build_registry(settings)
    assert variable in str(err.value)


def test_a_known_subset_of_the_models_is_fine():
    settings = make_settings(BHASHINI_TRANSLATION_MODELS="bhashini/iiith/nmt-all", BHASHINI_TRANSLITERATION_MODELS="")
    assert build_registry(settings).names == ("bhashini",)


async def test_aclose_closes_every_provider():
    one, two = FakeProvider(name="one"), FakeProvider(name="two")
    registry = ProviderRegistry({"one": one, "two": two})
    await registry.aclose()
    assert one.closed and two.closed


def test_describe_lists_tasks_models_and_languages_of_bhashini():
    (described,) = build_registry(make_settings()).describe()
    assert described["name"] == "bhashini"
    assert set(described["tasks"]) == {"translation", "transliteration"}
    translation = {entry["model"]: entry["languages"] for entry in described["tasks"]["translation"]}
    assert list(translation) == list(make_settings().bhashini_translation_models)
    assert "kn" in translation["bhashini/bodhan/Indic-trans-v4"] and "ur" in translation["bhashini/iiith/nmt-all"]
    assert [entry["model"] for entry in described["tasks"]["transliteration"]] == ["ai4bharat/indicxlit--cpu-fsv2"]


def test_describe_leaves_out_a_task_without_models_and_gives_none_when_languages_are_not_listed():
    registry = ProviderRegistry({"fake": FakeProvider(translation_models=("m1",), transliteration_models=())})
    assert registry.describe() == [{"name": "fake", "tasks": {"translation": [{"model": "m1", "languages": None}]}}]


def test_describe_uses_the_languages_of_a_provider_that_lists_them():
    registry = ProviderRegistry({"fake": FakeProvider(translation_models=("m1",), languages=("kn", "en"))})
    assert registry.describe()[0]["tasks"]["translation"] == [{"model": "m1", "languages": ["kn", "en"]}]


def test_a_provider_that_cannot_start_stops_the_startup_with_its_name_and_a_safe_message(monkeypatch, tmp_path):
    key = tmp_path / "key.json"
    key.write_text("{}")

    class Broken:
        def __init__(self, settings):
            raise ProviderError("key file is not readable", ERROR_AUTH)

    stub = types.ModuleType(GOOGLE_MODULE)
    stub.GoogleProvider = Broken
    monkeypatch.setitem(sys.modules, GOOGLE_MODULE, stub)
    settings = make_settings(ALLOWED_PROVIDERS="bhashini,google", GOOGLE_PROJECT_ID="p", GOOGLE_APPLICATION_CREDENTIALS=str(key))
    with pytest.raises(ValueError) as err:
        build_registry(settings)
    assert str(err.value) == "provider 'google' could not start: key file is not readable"
