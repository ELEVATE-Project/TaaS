"""Pure-function behaviours that were found untested by mutation testing: matching boundaries and ordering, csv and export id."""
from __future__ import annotations

import datetime as dt
import uuid
from dataclasses import dataclass, field

from translation_service.glossary.export import export_id_for, pivot_rows, to_csv
from translation_service.glossary.matching import apply_rules, build_rule, order_rules

UPDATED = dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc)


def run(rules, source: str, output: str, mode: str = "replace"):
    return apply_rules(order_rules(rules), source_text=source, output_text=output, mode=mode)


# ------------------------------------------------------------------ matching
def test_a_term_that_starts_right_after_a_virama_is_not_at_a_word_start():
    # "ವ್ಯಾಪಾರ" is ವ + virama (category Mn) + ಯಾಪಾರ: the shorter term would start in the middle of the word
    rule = build_rule("1", english_term="trade", native_term="ಯಾಪಾರ", also_ok=[], wrong_english=["business"])
    outcome = run([rule], "ವ್ಯಾಪಾರ", "business")
    assert outcome.text == "business"
    assert outcome.actions == []


def test_the_same_term_at_the_start_of_the_word_does_match():
    rule = build_rule("1", english_term="trade", native_term="ಯಾಪಾರ", also_ok=[], wrong_english=["business"])
    assert run([rule], "ಯಾಪಾರ", "business").text == "trade"


def test_overlapping_occurrences_count_once_so_the_replacement_cap_is_one():
    rule = build_rule("1", english_term="farming", native_term="aa", also_ok=[], wrong_english=["x"])
    assert run([rule], "aaa", "x x x").text == "farming x x"


def test_two_separate_occurrences_count_twice():
    rule = build_rule("1", english_term="farming", native_term="aa", also_ok=[], wrong_english=["x"])
    assert run([rule], "aa aa", "x x x").text == "farming farming x"


def test_only_the_first_letter_is_made_a_capital_so_an_english_term_in_capitals_keeps_them():
    rule = build_rule("1", english_term="ASHA worker", native_term="ಆಶಾ", also_ok=[], wrong_english=["helper"])
    assert run([rule], "ಆಶಾ", "Helper").text == "ASHA worker"
    assert run([rule], "ಆಶಾ", "helper").text == "ASHA worker"


def test_a_capital_is_kept_for_an_english_term_that_starts_in_lower_case():
    rule = build_rule("1", english_term="asha worker", native_term="ಆಶಾ", also_ok=[], wrong_english=["helper"])
    assert run([rule], "ಆಶಾ", "Helper").text == "Asha worker"


def test_rules_with_the_same_native_term_are_ordered_by_english_term_ignoring_case():
    zebra = build_rule("1", english_term="Zebra", native_term="ಪದ", also_ok=[], wrong_english=[])
    apple = build_rule("2", english_term="apple", native_term="ಪದ", also_ok=[], wrong_english=[])
    assert [r.english_term for r in order_rules([zebra, apple])] == ["apple", "Zebra"]
    assert [r.english_term for r in order_rules([apple, zebra])] == ["apple", "Zebra"]


# ------------------------------------------------------------------ export.py
@dataclass
class Row:
    english_term: str
    language: str = "kn"
    native_term: str = "ಪದ"
    created_at: dt.datetime = UPDATED
    updated_at: dt.datetime = UPDATED
    id: uuid.UUID = field(default_factory=uuid.uuid4)


def test_csv_lines_end_with_crlf_and_there_is_no_bare_line_feed():
    data = to_csv([["a", *[""] * 22], ["b", *[""] * 22]])
    assert data.count(b"\r\n") == 3
    assert b"\n" not in data.replace(b"\r\n", b"")


def test_pivot_orders_english_terms_ignoring_case():
    rows = pivot_rows([Row("banana", native_term="ಬ"), Row("Apple", native_term="ಎ")])
    assert [row[0] for row in rows] == ["Apple", "banana"]
    mixed = pivot_rows([Row("Banana", native_term="ಬ"), Row("apple", native_term="ಎ")])
    assert [row[0] for row in mixed] == ["apple", "Banana"]                  # a plain string sort would put the capital first


def test_the_export_id_does_not_depend_on_the_order_of_the_entries():
    entries = [Row("a", native_term="1"), Row("b", native_term="2"), Row("c", native_term="3")]
    assert export_id_for("t1", "ready", entries) == export_id_for("t1", "ready", list(reversed(entries)))


def test_the_export_id_differs_by_tenant_even_with_no_entries():
    assert export_id_for("t1", "ready", []) != export_id_for("t2", "ready", [])
    entries = [Row("a")]
    assert export_id_for("t1", "ready", entries) != export_id_for("t2", "ready", entries)


def test_the_export_id_differs_by_status_filter_even_with_no_entries():
    assert export_id_for("t1", "ready", []) != export_id_for("t1", "all", [])
    entries = [Row("a")]
    assert export_id_for("t1", "ready", entries) != export_id_for("t1", "draft", entries)


def test_the_export_id_changes_with_an_entry_update_and_is_stable_otherwise():
    entry = Row("a")
    first = export_id_for("t1", "ready", [entry])
    assert first == export_id_for("t1", "ready", [entry])
    entry.updated_at = UPDATED + dt.timedelta(microseconds=1)
    assert export_id_for("t1", "ready", [entry]) != first
