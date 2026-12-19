from __future__ import annotations

import pytest

from translation_service.glossary.languages import ENTRY_LANGUAGES, LANGUAGE_CODES, TEMPLATE_HEADERS, header_for, is_entry_language

EXPECTED_HEADERS = [
    "en | English", "as | Assamese", "bn | Bengali", "brx | Bodo", "doi | Dogri", "gom | Konkani", "gu | Gujarati", "hi | Hindi",
    "kn | Kannada", "ks | Kashmiri", "mai | Maithili", "ml | Malayalam", "mni | Manipuri", "mr | Marathi", "ne | Nepali", "or | Odia",
    "pa | Punjabi", "sa | Sanskrit", "sat | Santali", "sd | Sindhi", "ta | Tamil", "te | Telugu", "ur | Urdu",
]


def test_the_template_has_the_23_headers_in_order_with_their_exact_text():
    assert list(TEMPLATE_HEADERS) == EXPECTED_HEADERS
    assert len(TEMPLATE_HEADERS) == 23


def test_codes_are_the_part_before_the_bar_and_english_comes_first():
    assert LANGUAGE_CODES[0] == "en"
    assert LANGUAGE_CODES[8] == "kn"
    assert len(set(LANGUAGE_CODES)) == 23


def test_entries_are_written_in_the_22_other_languages():
    assert len(ENTRY_LANGUAGES) == 22
    assert "en" not in ENTRY_LANGUAGES
    assert ENTRY_LANGUAGES == LANGUAGE_CODES[1:]


@pytest.mark.parametrize("code, header", [("kn", "kn | Kannada"), ("brx", "brx | Bodo"), ("en", "en | English")])
def test_header_for_a_code(code, header):
    assert header_for(code) == header


def test_header_for_an_unknown_code_is_an_error():
    with pytest.raises(KeyError):
        header_for("xx")


@pytest.mark.parametrize("code, expected", [("kn", True), ("en", False), ("xx", False), ("KN", False), ("", False)])
def test_is_entry_language(code, expected):
    assert is_entry_language(code) is expected
