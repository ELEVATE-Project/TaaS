"""build_registry: which providers it builds, lazy Google, and the fail-fast checks."""
from __future__ import annotations

import sys
import types

import pytest

from tests.conftest import make_settings
from tests.helpers_core import FakeProvider
from tests.helpers_detect import DetectOnlyProvider, FakeFullProvider
from tests.helpers_google import FakeClient
from translation_service.errors import ERROR_AUTH, ProviderError
from translation_service.providers.bhashini import BhashiniProvider
from translation_service.providers.google import GoogleProvider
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
    assert set(described["tasks"]) == {"translation", "transliteration", "detection"}
    assert described["transliterate_translate"] is True
    translation = {entry["model"]: entry["languages"] for entry in described["tasks"]["translation"]}
    assert list(translation) == list(make_settings().bhashini_translation_models)
    assert "kn" in translation["bhashini/bodhan/Indic-trans-v4"] and "ur" in translation["bhashini/iiith/nmt-all"]
    assert [entry["model"] for entry in described["tasks"]["transliteration"]] == ["ai4bharat/indicxlit--cpu-fsv2"]


def test_describe_leaves_out_a_task_without_models_and_gives_none_when_languages_are_not_listed():
    registry = ProviderRegistry({"fake": FakeProvider(translation_models=("m1",), transliteration_models=())})
    assert registry.describe() == [{"name": "fake", "tasks": {"translation": [{"model": "m1", "languages": None}]},
                                    "transliterate_translate": False}]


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


def test_describe_lists_the_detection_models_of_bhashini_without_languages():
    (described,) = build_registry(make_settings()).describe()
    assert described["tasks"]["detection"] == [
        {"model": "bhashini/iiiith/indic-lang-detection-all", "languages": None},
        {"model": "bhashini/indic-lang-detection-all", "languages": None},
        {"model": "bhashini/indic/tld", "languages": None}]
    assert described["transliterate_translate"] is True


def test_describe_follows_the_detection_setting_and_leaves_the_task_out_when_the_list_is_empty():
    (described,) = build_registry(make_settings(BHASHINI_DETECTION_MODELS="bhashini/indic/tld")).describe()
    assert described["tasks"]["detection"] == [{"model": "bhashini/indic/tld", "languages": None}]
    (described,) = build_registry(make_settings(BHASHINI_DETECTION_MODELS="")).describe()
    assert "detection" not in described["tasks"] and described["transliterate_translate"] is True


def test_a_detection_model_needs_no_language_table_at_startup():
    assert build_registry(make_settings(BHASHINI_DETECTION_MODELS="vendor/new-detector")).names == ("bhashini",)


def test_describe_says_that_transliterate_translate_needs_both_a_translation_and_a_transliteration_model():
    (described,) = build_registry(make_settings(BHASHINI_TRANSLITERATION_MODELS="")).describe()
    assert described["transliterate_translate"] is False and "transliteration" not in described["tasks"]
    (described,) = build_registry(make_settings(BHASHINI_TRANSLATION_MODELS="")).describe()
    assert described["transliterate_translate"] is False and "translation" not in described["tasks"]


def test_describe_of_a_google_provider_has_detection_and_no_transliterate_translate():
    settings = make_settings(ALLOWED_PROVIDERS="bhashini,google", GOOGLE_PROJECT_ID="p", GOOGLE_APPLICATION_CREDENTIALS=__file__,
                             GOOGLE_TRANSLITERATION_MODELS="some/model")
    registry = ProviderRegistry({"google": GoogleProvider(settings, client=FakeClient())})
    (described,) = registry.describe()
    assert described["tasks"]["detection"] == [{"model": "language-detection/default", "languages": None}]
    assert "translation" in described["tasks"] and "transliteration" in described["tasks"]
    assert described["transliterate_translate"] is False        # it has a transliteration model but cannot do the combined call


def test_describe_of_a_provider_with_both_optional_capabilities():
    registry = ProviderRegistry({"full": FakeFullProvider(detection_models=("d1", "d2"))})
    assert registry.describe() == [{"name": "full", "transliterate_translate": True, "tasks": {
        "translation": [{"model": "m1", "languages": None}], "transliteration": [{"model": "x1", "languages": None}],
        "detection": [{"model": "d1", "languages": None}, {"model": "d2", "languages": None}]}}]


def test_describe_leaves_detection_out_for_a_provider_that_has_no_detection_model_or_no_detector():
    registry = ProviderRegistry({"none": FakeFullProvider(detection_models=()), "plain": FakeProvider()})
    described = {entry["name"]: entry for entry in registry.describe()}
    assert "detection" not in described["none"]["tasks"] and described["none"]["transliterate_translate"] is True
    assert "detection" not in described["plain"]["tasks"] and described["plain"]["transliterate_translate"] is False


def test_describe_of_a_detector_that_cannot_transliterate_and_translate():
    (described,) = ProviderRegistry({"d": DetectOnlyProvider()}).describe()
    assert described["tasks"]["detection"] == [{"model": "d1", "languages": None}] and described["transliterate_translate"] is False
