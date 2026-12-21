"""detect_script: the local guess of a text's script, from the Unicode blocks of its letters. Texts are made up."""
from __future__ import annotations

import pytest

from translation_service.providers.scripts import detect_script, script_of_char


@pytest.mark.parametrize("text, script", [
    ("nanage shikshaka aagabeku", "Latn"),
    ("I want to be a teacher", "Latn"),
    ("café résumé", "Latn"),
    ("ನನಗೆ ಶಿಕ್ಷಕ ಆಗಬೇಕು", "Knda"),
    ("मुझे शिक्षक बनना है", "Deva"),
    ("எனக்கு ஆசிரியர் ஆக வேண்டும்", "Taml"),
    ("నాకు ఉపాధ్యాయుడు కావాలి", "Telu"),
    ("എനിക്ക് അധ്യാപകൻ ആകണം", "Mlym"),
    ("আমি শিক্ষক হতে চাই", "Beng"),
    ("ਮੈਂ ਅਧਿਆਪਕ ਬਣਨਾ ਚਾਹੁੰਦਾ ਹਾਂ", "Guru"),
    ("મારે શિક્ષક બનવું છે", "Gujr"),
    ("ମୁଁ ଶିକ୍ଷକ ହେବାକୁ ଚାହୁଁ", "Orya"),
    ("مجھے استاد بننا ہے", "Arab"),
    ("ᱟᱢ ᱥᱟᱱᱛᱟᱲᱤ", "Olck"),
    ("ꯑꯩ ꯃꯤꯇꯩ", "Mtei"),
])
def test_the_script_of_a_text_in_one_script(text, script):
    assert detect_script(text) == script


def test_the_script_with_most_letters_wins_in_a_mixed_text():
    assert detect_script("ನನಗೆ ಶಿಕ್ಷಕ ಆಗಬೇಕು ok") == "Knda"
    assert detect_script("my teacher said ನನಗೆ") == "Latn"
    assert detect_script("नमस्ते hello world") == "Latn"      # ten Latin letters against six Devanagari letters and marks
    assert detect_script("नमस्ते ok") == "Deva"


def test_combining_marks_count_as_letters_of_their_script():
    # 'ಕ' + virama + 'ಷ' + vowel sign: the marks belong to Kannada
    assert detect_script("\u0c95\u0ccd\u0cb7\u0cbf") == "Knda"
    assert detect_script("\u0915\u094d\u0937\u093f") == "Deva"


def test_a_tie_goes_to_the_script_seen_first():
    assert detect_script("ab ಕಖ") == "Latn"
    assert detect_script("ಕಖ ab") == "Knda"
    assert detect_script("कख ab") == "Deva"


@pytest.mark.parametrize("text", ["", "   ", "12345", "2026-12-20", "!!! ??? ...", "।।", "॥ ।", "😀🙂", "₹ 500", "\n\t"])
def test_a_text_without_a_letter_of_a_known_script_has_no_script(text):
    assert detect_script(text) is None


def test_digits_and_punctuation_are_not_counted():
    assert detect_script("ಕ 1234567890 ।।।। ,,,,, !!!!") == "Knda"          # one letter beats any number of digits and marks
    assert detect_script("a ೧೨೩೪೫೬೭೮೯ ।।।।") == "Latn"                      # Kannada digits are not Kannada letters
    assert detect_script("१२३४ ab") == "Latn"                               # Devanagari digits


def test_the_devanagari_danda_is_not_a_letter():
    assert script_of_char("।") is None
    assert script_of_char("॥") is None
    assert detect_script("a।।।।।।") == "Latn"


def test_an_unlisted_script_is_ignored():
    assert detect_script("你好世界") is None
    assert detect_script("你好 abc") == "Latn"
    assert detect_script("привет") is None


@pytest.mark.parametrize("char, script", [("a", "Latn"), ("Z", "Latn"), ("é", "Latn"), ("ಕ", "Knda"), ("क", "Deva"), ("ا", "Arab")])
def test_script_of_char_for_letters(char, script):
    assert script_of_char(char) == script


@pytest.mark.parametrize("char", ["1", " ", ".", "೧", "१", "-", "😀"])
def test_script_of_char_is_none_for_a_non_letter(char):
    assert script_of_char(char) is None
