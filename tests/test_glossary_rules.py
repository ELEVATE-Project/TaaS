from __future__ import annotations

import unicodedata

import pytest

from translation_service.glossary.rules import (
    InvalidEntry,
    check_lists_do_not_overlap,
    clean_english_term,
    clean_language,
    clean_native_term,
    clean_query,
    clean_term,
    clean_word_list,
    is_noncharacter,
)

FARMING = "ವ್ಯವಸಾಯ"


def test_a_term_is_trimmed():
    assert clean_english_term("  farming \t", 100) == "farming"


def test_english_is_stored_as_given_apart_from_trimming():
    assert clean_english_term("Farming", 100) == "Farming"


@pytest.mark.parametrize("value", ["", "   ", "\t\n"])
def test_an_empty_term_is_refused(value):
    with pytest.raises(InvalidEntry, match="english_term must not be empty"):
        clean_english_term(value, 100)


@pytest.mark.parametrize("value", ["farm\x00ing", "farm\ning", "farm\ting", "a b", "a b", "a\x7fb"])
def test_control_characters_inside_a_term_are_refused(value):
    with pytest.raises(InvalidEntry, match="control characters"):
        clean_english_term(value, 100)


@pytest.mark.parametrize("value", ["​farming", "farming​", "﻿farming", "farming⁠"])
def test_invisible_padding_at_the_edges_is_refused(value):
    with pytest.raises(InvalidEntry, match="invisible character"):
        clean_english_term(value, 100)


def test_joiners_are_allowed_inside_and_at_the_edge_of_an_indic_term():
    assert clean_native_term("ಕ‍್ಷ", 100) == unicodedata.normalize("NFC", "ಕ‍್ಷ")
    assert clean_native_term("ಕ್ಷ‌", 100).endswith("‌")


def test_the_length_limit_counts_characters_after_trimming():
    assert clean_english_term(" " + "a" * 100 + " ", 100) == "a" * 100
    with pytest.raises(InvalidEntry, match="at most 100 characters"):
        clean_english_term("a" * 101, 100)


def test_the_length_limit_of_the_native_term_counts_characters_not_bytes():
    assert len(clean_native_term(FARMING * 10, 100)) == len(FARMING) * 10
    with pytest.raises(InvalidEntry, match="at most 10 characters"):
        clean_native_term(FARMING * 2, 10)


def test_the_error_never_holds_the_value():
    with pytest.raises(InvalidEntry) as caught:
        clean_term("secret\x00answer", "english_term", 100)
    assert "secret" not in str(caught.value)


def test_the_native_term_is_stored_nfc_normalised():
    decomposed = unicodedata.normalize("NFD", "é")
    assert decomposed != "é"
    assert clean_native_term(decomposed, 100) == "é"


def test_a_native_term_of_joiners_only_is_refused():
    with pytest.raises(InvalidEntry, match="joiner"):
        clean_native_term("‌‍", 100)


@pytest.mark.parametrize("code", ["kn", "as", "ur", "sat"])
def test_a_template_language_is_accepted(code):
    assert clean_language(code) == code


def test_english_is_not_a_language_for_a_native_term():
    with pytest.raises(InvalidEntry, match="must not be 'en'"):
        clean_language("en")


@pytest.mark.parametrize("code", ["xx", "KN", "", "kan", "kn "])
def test_an_unknown_language_is_refused(code):
    with pytest.raises(InvalidEntry, match="template languages"):
        clean_language(code)


def test_word_lists_are_trimmed_and_keep_their_order():
    assert clean_word_list([" agriculture ", "Cultivation"], "also_ok", 100, "farming") == ["agriculture", "Cultivation"]


def test_an_empty_list_is_fine():
    assert clean_word_list([], "also_ok", 100, "farming") == []


def test_twenty_words_are_allowed_and_twenty_one_are_not():
    assert len(clean_word_list([f"w{i}" for i in range(20)], "also_ok", 100, "farming")) == 20
    with pytest.raises(InvalidEntry, match="at most 20 items"):
        clean_word_list([f"w{i}" for i in range(21)], "also_ok", 100, "farming")


def test_words_must_be_unique_ignoring_case():
    with pytest.raises(InvalidEntry, match="repeat a word"):
        clean_word_list(["Business", "business"], "wrong_english", 100, "farming")


def test_a_word_must_not_be_empty_or_too_long():
    with pytest.raises(InvalidEntry, match="also_ok item must not be empty"):
        clean_word_list(["ok", "  "], "also_ok", 100, "farming")
    with pytest.raises(InvalidEntry, match="at most 5 characters"):
        clean_word_list(["toolong"], "also_ok", 5, "farming")


@pytest.mark.parametrize("word", ["farming", "Farming", "organic farming", "farming tools"])
def test_a_word_must_not_contain_the_english_term(word):
    with pytest.raises(InvalidEntry, match="english_term itself"):
        clean_word_list([word], "wrong_english", 100, "farming")


def test_a_word_that_only_shares_letters_with_the_term_is_fine():
    assert clean_word_list(["farmingly", "farm"], "also_ok", 100, "farming") == ["farmingly", "farm"]


def test_the_two_lists_must_not_overlap_ignoring_case():
    check_lists_do_not_overlap(["agriculture"], ["business"])
    with pytest.raises(InvalidEntry, match="wrong_english must not repeat"):
        check_lists_do_not_overlap(["Business"], ["business"])


# ---- characters the database or a spreadsheet file cannot hold
LONE_SURROGATE = "\ud800"
NONCHARACTERS = ["\ufffe", "\uffff", "\ufdd0", "\ufdef", "\U0001fffe", "\U0001ffff", "\U0010ffff"]


@pytest.mark.parametrize("bad", [LONE_SURROGATE, *NONCHARACTERS])
def test_a_term_with_a_lone_surrogate_or_a_noncharacter_is_refused(bad):
    for clean in (clean_english_term, clean_native_term):
        with pytest.raises(InvalidEntry, match="surrogate or noncharacter"):
            clean("a" + bad + "b", 100)


def test_the_word_lists_refuse_them_too():
    with pytest.raises(InvalidEntry, match="surrogate or noncharacter"):
        clean_word_list(["ok", "bad" + LONE_SURROGATE], "also_ok", 100, "farming")


@pytest.mark.parametrize("ok", ["\ufffd", "\ufdcf", "\ufdf0", "\U0001fffd", "\U00010000"])
def test_code_points_next_to_the_noncharacters_are_fine(ok):
    assert clean_english_term("a" + ok, 100) == "a" + ok


def test_is_noncharacter_covers_every_plane():
    assert all(is_noncharacter(chr(plane * 0x10000 + low)) for plane in range(17) for low in (0xFFFE, 0xFFFF))
    assert not is_noncharacter("a")


def test_clean_query_trims_returns_none_for_blank_and_refuses_bad_characters():
    assert clean_query("  farm ") == "farm"
    assert clean_query("   ") is None
    for bad in ("a\x00b", "a\tb", "a" + LONE_SURROGATE, "a\uffffb"):
        with pytest.raises(InvalidEntry):
            clean_query(bad)
