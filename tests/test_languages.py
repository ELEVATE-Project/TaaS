"""The language tables of the Bhashini models."""
from __future__ import annotations

import pytest

from translation_service.config import BHASHINI_DEFAULT_TRANSLATION_MODELS, BHASHINI_DEFAULT_TRANSLITERATION_MODELS
from translation_service.providers.languages import LANGUAGES_BY_MODEL, languages_of, supports_language, supports_pair

INDICTRANS = ("bhashini/bodhan/Indic-trans-v4", "ai4bharat/indictrans-v2-all-gpu--t4")


def test_every_default_model_has_a_table():
    defaults = BHASHINI_DEFAULT_TRANSLATION_MODELS.split(",") + BHASHINI_DEFAULT_TRANSLITERATION_MODELS.split(",")
    assert all(model in LANGUAGES_BY_MODEL for model in defaults)


@pytest.mark.parametrize("model", INDICTRANS)
def test_indictrans_has_nineteen_languages_and_not_urdu(model):
    languages = languages_of(model)
    assert languages is not None and len(languages) == 19
    assert {"en", "kn", "hi", "mr", "te", "or", "ta", "gu", "ml", "bn", "as"} <= languages
    assert "ur" not in languages and "pa" not in languages


def test_the_two_indictrans_deployments_speak_the_same_languages():
    assert languages_of(INDICTRANS[0]) == languages_of(INDICTRANS[1])


def test_nmt_all_adds_punjabi_and_urdu():
    languages = languages_of("bhashini/iiith/nmt-all")
    assert languages is not None
    assert {"pa", "ur", "tu", "bho", "mai", "brx", "kn", "en"} <= languages


def test_indicxlit_has_twenty_four_languages():
    languages = languages_of("ai4bharat/indicxlit--cpu-fsv2")
    assert languages is not None and len(languages) == 24
    assert {"si", "pa", "ur", "mai", "brx", "en", "kn"} <= languages


def test_an_unknown_model_has_no_table():
    assert languages_of("no/such-model") is None


@pytest.mark.parametrize("code, expected", [("kn", True), ("en", True), ("xx", False), ("", False), ("KN", False), ("mni-Mtei", False)])
def test_supports_language(code, expected):
    assert supports_language("bhashini/bodhan/Indic-trans-v4", code) is expected


def test_supports_language_is_false_for_an_unknown_model():
    assert supports_language("no/such-model", "kn") is False


def test_a_pair_needs_two_known_different_codes():
    model = "bhashini/bodhan/Indic-trans-v4"
    assert supports_pair(model, "kn", "en")
    assert supports_pair(model, "en", "kn")
    assert supports_pair(model, "kn", "hi")
    assert not supports_pair(model, "kn", "kn")
    assert not supports_pair(model, "kn", "ur")
    assert not supports_pair(model, "xx", "en")


def test_transliteration_goes_between_any_two_languages_of_the_model():
    model = "ai4bharat/indicxlit--cpu-fsv2"
    assert supports_pair(model, "en", "kn")
    assert supports_pair(model, "ur", "si")
    assert not supports_pair(model, "en", "lus")
