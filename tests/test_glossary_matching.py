"""The rules of plan 6.4, on the pure functions (no database)."""
from __future__ import annotations

import re

import pytest

from translation_service.glossary.matching import GlossaryRule, apply_rules, build_rule, match_form, order_rules, word_pattern

FARMING = "ವ್ಯವಸಾಯ"
FARMING_OBJECT = FARMING + "ವನ್ನು"          # the word with an object ending (a suffix)


def farming_rule(entry_id: str = "e1", **overrides) -> GlossaryRule:
    values = dict(english_term="farming", native_term=FARMING, also_ok=["agriculture", "cultivation"], wrong_english=["business"])
    values.update(overrides)
    return build_rule(entry_id, **values)


def run(rules, source: str, output: str, mode: str = "replace"):
    return apply_rules(order_rules(rules), source_text=source, output_text=output, mode=mode)


# ---- the real cases
def test_a_sentence_with_business_is_replaced():
    outcome = run([farming_rule()], f"ನನಗೆ {FARMING} ಮಾಡಬೇಕು", "I want to do business and live a good life.")
    assert outcome.text == "I want to do farming and live a good life."
    assert outcome.status == "ok"
    assert outcome.corrected is True
    assert len(outcome.actions) == 1
    action = outcome.actions[0]
    assert (action.entry_id, action.term, action.action) == ("e1", "farming", "replaced")
    assert (action.from_text, action.to_text) == ("business", "farming")


def test_a_one_word_answer_keeps_its_capital():
    outcome = run([farming_rule()], FARMING, "Business")
    assert outcome.text == "Farming"
    assert outcome.actions[0].from_text == "Business"
    assert outcome.actions[0].to_text == "Farming"


def test_agriculture_and_business_is_left_alone_because_the_also_ok_word_is_there():
    outcome = run([farming_rule()], FARMING, "Agriculture and business")
    assert outcome.text == "Agriculture and business"
    assert outcome.status == "ok"
    assert outcome.corrected is False
    assert outcome.actions == []


def test_the_english_term_itself_counts_as_right():
    outcome = run([farming_rule()], FARMING, "Farming and business")
    assert (outcome.text, outcome.status, outcome.actions) == ("Farming and business", "ok", [])


def test_a_source_with_a_suffix_still_matches():
    outcome = run([farming_rule()], f"ನಾನು {FARMING_OBJECT} ಇಷ್ಟಪಡುತ್ತೇನೆ", "I like business")
    assert outcome.text == "I like farming"


def test_a_source_without_the_term_does_nothing():
    outcome = run([farming_rule()], "ನನಗೆ ಮನೆ ಬೇಕು", "I want a house and business")
    assert outcome.text == "I want a house and business"
    assert outcome.status == "ok"
    assert outcome.actions == []


def test_a_term_inside_a_longer_word_does_not_match_because_it_must_start_at_a_boundary():
    outcome = run([farming_rule()], "ಅ" + FARMING, "business")
    assert outcome.actions == []
    assert outcome.text == "business"


def test_a_term_after_a_digit_or_punctuation_starts_a_word():
    assert run([farming_rule()], "1" + FARMING, "business").text == "farming"
    assert run([farming_rule()], "(" + FARMING + ")", "business").text == "farming"


def test_an_output_with_neither_right_nor_wrong_needs_review_in_both_modes():
    for mode in ("replace", "flag"):
        outcome = run([farming_rule()], FARMING, "I like to work the land", mode)
        assert outcome.text == "I like to work the land"
        assert outcome.status == "needs_review"
        assert outcome.corrected is False
        assert [(a.action, a.from_text, a.to_text) for a in outcome.actions] == [("flagged", None, None)]


def test_flag_mode_leaves_the_text_and_flags_the_known_wrong_word():
    outcome = run([farming_rule()], FARMING, "I do business", mode="flag")
    assert outcome.text == "I do business"
    assert outcome.status == "needs_review"
    assert outcome.corrected is False
    assert [(a.action, a.from_text, a.to_text) for a in outcome.actions] == [("flagged", "business", None)]


def test_flag_mode_still_says_ok_when_the_output_is_right():
    outcome = run([farming_rule()], FARMING, "I do farming", mode="flag")
    assert (outcome.status, outcome.actions) == ("ok", [])


def test_an_entry_without_wrong_english_can_only_flag_even_in_replace_mode():
    outcome = run([farming_rule(wrong_english=[])], FARMING, "I do business", mode="replace")
    assert outcome.text == "I do business"
    assert outcome.status == "needs_review"
    assert outcome.actions[0].action == "flagged"


# ---- replacement details
def test_replacements_are_capped_by_the_number_of_matches_in_the_source():
    outcome = run([farming_rule()], FARMING, "business is business, they said business")
    assert outcome.text == "farming is business, they said business"


def test_two_matches_in_the_source_allow_two_replacements():
    outcome = run([farming_rule()], f"{FARMING} ಮತ್ತು {FARMING_OBJECT}", "business is business, they said business")
    assert outcome.text == "farming is farming, they said business"


def test_the_cap_counts_each_occurrence_of_the_native_term_once_even_when_it_has_suffixes():
    outcome = run([farming_rule()], f"{FARMING}{FARMING}", "business and business")
    assert outcome.text == "farming and business"


def test_the_capital_is_kept_only_where_the_replaced_word_had_one():
    outcome = run([farming_rule()], f"{FARMING} {FARMING}", "Business first, business later")
    assert outcome.text == "Farming first, farming later"


def test_an_english_term_with_its_own_capital_is_used_as_given_for_a_lowercase_word():
    outcome = run([farming_rule(english_term="Delhi", wrong_english=["capital"], also_ok=[])], FARMING, "the capital")
    assert outcome.text == "the Delhi"


def test_the_matched_word_is_a_whole_word_so_business_inside_businesses_is_not_replaced():
    outcome = run([farming_rule()], FARMING, "many businesses here")
    assert outcome.text == "many businesses here"
    assert outcome.status == "needs_review"


def test_a_phrase_matches_across_any_whitespace_and_case():
    rule = farming_rule(wrong_english=["small  business"])
    assert run([rule], FARMING, "A Small\nBusiness helps").text == "A Farming helps"


def test_the_longest_wrong_phrase_wins_over_a_shorter_word():
    rule = farming_rule(wrong_english=["business", "business class"])
    assert run([rule], FARMING, "business class").text == "farming"


def test_regex_characters_in_terms_are_plain_text():
    rule = farming_rule(english_term="c++", wrong_english=["(business)", "a.b"], also_ok=[])
    assert run([rule], FARMING, "an (business) here").text == "an c++ here"
    assert run([rule], FARMING, "axb").status == "needs_review"


# ---- normalisation
def test_a_source_in_a_different_unicode_form_matches():
    term = "é"
    decomposed = "é"
    rule = farming_rule(native_term=term)
    assert run([rule], "a " + decomposed + "x", "business").text == "farming"


def test_joiners_in_the_source_or_in_the_term_do_not_prevent_a_match():
    rule = farming_rule(native_term="ಕ್ಷ")
    assert run([rule], "ಕ‍್ಷ", "business").text == "farming"
    assert run([farming_rule(native_term="ಕ‌್ಷ")], "ಕ್ಷ", "business").text == "farming"


def test_match_form_is_nfc_without_joiners():
    assert match_form("é‌‍") == "é"


# ---- several entries
def test_the_longest_native_term_is_applied_first():
    short = farming_rule("short", english_term="farming", native_term=FARMING, wrong_english=["business"])
    long = farming_rule("long", english_term="organic farming", native_term="ಸಾವಯವ " + FARMING,
                        wrong_english=["organic business"], also_ok=[])
    assert [r.entry_id for r in order_rules([short, long])] == ["long", "short"]
    outcome = run([short, long], "ಸಾವಯವ " + FARMING, "organic business")
    assert outcome.text == "organic farming"
    assert [a.entry_id for a in outcome.actions] == ["long"]


def test_a_stretch_matched_by_a_longer_term_is_not_counted_again_by_a_shorter_one():
    farmer = farming_rule("farmer", english_term="farmer", native_term=FARMING + "ಕ", wrong_english=["trader"], also_ok=[])
    outcome = run([farming_rule(), farmer], FARMING + "ಕ", "a trader")
    assert outcome.text == "a farmer"
    assert [a.entry_id for a in outcome.actions] == ["farmer"]


def test_the_shorter_term_still_applies_to_its_own_occurrence_elsewhere_in_the_source():
    farmer = farming_rule("farmer", english_term="farmer", native_term=FARMING + "ಕ", wrong_english=["trader"], also_ok=[])
    outcome = run([farming_rule(), farmer], f"{FARMING}ಕ ಮತ್ತು {FARMING}", "a trader and business")
    assert outcome.text == "a farmer and farming"
    assert [a.entry_id for a in outcome.actions] == ["farmer", "e1"]


def test_two_unrelated_entries_both_act_and_the_item_stays_ok_when_both_replace():
    water = build_rule("w", english_term="water", native_term="ನೀರು", also_ok=[], wrong_english=["rain"])
    outcome = run([farming_rule(), water], f"{FARMING} ನೀರು", "business needs rain")
    assert outcome.text == "farming needs water"
    assert outcome.status == "ok"
    assert len(outcome.actions) == 2


def test_one_entry_that_replaces_and_one_that_flags_give_a_corrected_item_that_needs_review():
    water = build_rule("w", english_term="water", native_term="ನೀರು", also_ok=[], wrong_english=["rain"])
    outcome = run([farming_rule(), water], f"{FARMING} ನೀರು", "business needs soil")
    assert outcome.text == "farming needs soil"
    assert outcome.corrected is True
    assert outcome.status == "needs_review"
    assert sorted(a.action for a in outcome.actions) == ["flagged", "replaced"]


def test_one_entry_acts_at_most_once_per_item_even_with_several_wrong_words_and_matches():
    rule = farming_rule(wrong_english=["business", "trade"])
    outcome = run([rule], f"{FARMING} {FARMING}", "business and trade")
    assert outcome.text == "farming and farming"
    assert len(outcome.actions) == 1


@pytest.mark.parametrize("farming_id, agriculture_id", [("a", "b"), ("b", "a")])
def test_two_entries_with_the_same_native_term_both_act_whatever_their_ids(farming_id, agriculture_id):
    farming = farming_rule(farming_id, also_ok=[], wrong_english=["business"])
    agriculture = farming_rule(agriculture_id, english_term="agriculture", also_ok=[], wrong_english=["trade"])
    outcome = run([farming, agriculture], FARMING, "business and trade")
    assert outcome.text == "farming and agriculture"
    assert outcome.status == "ok"
    assert sorted(a.term for a in outcome.actions) == ["agriculture", "farming"]
    assert all(a.action == "replaced" for a in outcome.actions)


def test_with_the_same_native_term_one_flag_does_not_hide_the_other_entry():
    farming = farming_rule("f", also_ok=[], wrong_english=["business"])
    agriculture = farming_rule("g", english_term="agriculture", also_ok=[], wrong_english=["trade"])
    outcome = run([farming, agriculture], FARMING, "trade only", mode="flag")
    assert outcome.status == "needs_review"
    assert [(a.term, a.action, a.from_text) for a in outcome.actions] == [("agriculture", "flagged", "trade"), ("farming", "flagged", None)]


def test_equal_native_terms_are_ordered_by_english_term_then_id():
    rules = [farming_rule("2", english_term="b"), farming_rule("1", english_term="b"), farming_rule("9", english_term="A"),
             farming_rule("0", native_term=FARMING + "x")]
    assert [r.entry_id for r in order_rules(rules)] == ["0", "9", "1", "2"]


def test_each_entry_of_an_equal_native_group_has_its_own_cap_and_the_group_masks_the_span_for_a_shorter_term():
    farming = farming_rule("f", also_ok=[], wrong_english=["business"])
    agriculture = farming_rule("g", english_term="agriculture", also_ok=[], wrong_english=["business"])
    shorter = farming_rule("s", english_term="farm", native_term=FARMING[:-1], also_ok=[], wrong_english=["shop"])
    outcome = run([farming, agriculture, shorter], FARMING, "business and business and shop")
    assert outcome.text == "agriculture and farming and shop"                   # one source match each; "agriculture" comes first
    assert [a.term for a in outcome.actions] == ["agriculture", "farming"]       # the shorter term sees a masked source: no action


def test_an_entry_whose_native_form_is_empty_never_acts():
    rule = GlossaryRule(entry_id="x", english_term="farming", native_form="", right_pattern=word_pattern(["farming"]), wrong_pattern=None)
    assert run([rule], FARMING, "anything").actions == []


# ---- word_pattern
def test_word_pattern_needs_a_word():
    with pytest.raises(ValueError):
        word_pattern([])


def test_word_pattern_boundaries_are_word_characters():
    pattern = word_pattern(["farm"])
    assert pattern.search("a farm.") is not None
    assert pattern.search("farmer") is None
    assert pattern.search("my_farm") is None
    assert pattern.flags & re.IGNORECASE


def test_a_short_term_does_not_match_inside_the_suffix_of_a_word_a_longer_term_matched():
    farming = build_rule("k", english_term="farming", native_term="ಕೃಷಿ", also_ok=["farmers"], wrong_english=[])
    calf = build_rule("c", english_term="calf", native_term="ಕರು", also_ok=[], wrong_english=["cow"])
    outcome = run([farming, calf], "ಕೃಷಿಕರು", "farmers cow")
    assert outcome.text == "farmers cow"
    assert outcome.actions == []


def test_the_short_term_still_matches_as_its_own_word_next_to_the_masked_one():
    farming = build_rule("k", english_term="farming", native_term="ಕೃಷಿ", also_ok=["farmers"], wrong_english=[])
    calf = build_rule("c", english_term="calf", native_term="ಕರು", also_ok=[], wrong_english=["cow"])
    assert run([farming, calf], "ಕೃಷಿಕರು ಕರು", "farmers cow").text == "farmers calf"
