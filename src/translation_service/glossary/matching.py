"""
Pure text matching of the glossary (plan section 6.4): no database, no clock, no I/O, so every rule is unit tested directly.

Two sides are matched differently:
- the native term in the source text: compared after NFC normalisation with the invisible joiners U+200C and U+200D removed, must start
  at a word boundary and may be followed by more letters or marks (Indic words take suffixes);
- English words in the output: whole words (or whole phrases), case ignored.
"""
from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from itertools import groupby
from typing import Literal

from translation_service.schemas import GlossaryAction

_JOINERS = dict.fromkeys((0x200C, 0x200D))      # ZWNJ and ZWJ: written differently by different keyboards and models, never meaningful here
_MASK = "\uffff"                                # a noncharacter: not a letter, not a mark, never in real text


def match_form(text: str) -> str:
    """NFC with the invisible joiners removed: the form in which native terms and source texts are compared."""
    return unicodedata.normalize("NFC", text).translate(_JOINERS)


def word_pattern(words: Iterable[str]) -> re.Pattern[str]:
    """
    A case-insensitive pattern that matches any of the given English words or phrases as a whole word.

    Built from re.escape so a term can never act as a regular expression. Spaces inside a phrase match any run of whitespace, and the
    longest alternative is tried first so "business class" wins over "business".
    """
    alternatives = []
    for word in sorted(set(words), key=lambda w: (-len(w), w)):
        tokens = word.split()
        alternatives.append(r"\s+".join(re.escape(token) for token in tokens))
    if len(alternatives) == 0:
        raise ValueError("word_pattern needs at least one word")
    return re.compile(r"(?<!\w)(?:" + "|".join(alternatives) + r")(?!\w)", re.IGNORECASE)


def _native_spans(source: str, term: str) -> list[tuple[int, int]]:
    """
    Where `term` occurs in `source` (both in match form), starting at a word boundary, not overlapping.

    A masked stretch (matched by a longer term) counts as part of a word: a shorter term must not start inside the suffix of a word that
    a longer term already matched.
    """
    spans: list[tuple[int, int]] = []
    position = source.find(term)
    while position != -1:
        if position == 0 or not _continues_a_word(source[position - 1]):
            spans.append((position, position + len(term)))
            position = source.find(term, position + len(term))
        else:
            position = source.find(term, position + 1)
    return spans


def _continues_a_word(char: str) -> bool:
    return char == _MASK or unicodedata.category(char)[0] in ("L", "M")


def _capitalise_like(word: str, model: str) -> str:
    """`word` with a leading capital when the replaced `model` had one."""
    if len(word) > 0 and len(model) > 0 and model[0].isupper():
        return word[0].upper() + word[1:]
    return word


@dataclass(frozen=True)
class GlossaryRule:
    """One entry prepared for matching. Built once when the entries are loaded, used for every item."""
    entry_id: str
    english_term: str
    native_form: str                                   # match_form of the native term
    right_pattern: re.Pattern[str]                     # english_term or any also_ok word
    wrong_pattern: re.Pattern[str] | None              # the wrong_english words; None when the entry has none (it can only flag)


def build_rule(entry_id: str, english_term: str, native_term: str, also_ok: Sequence[str], wrong_english: Sequence[str]) -> GlossaryRule:
    return GlossaryRule(
        entry_id=entry_id,
        english_term=english_term,
        native_form=match_form(native_term),
        right_pattern=word_pattern([english_term, *also_ok]),
        wrong_pattern=word_pattern(wrong_english) if len(wrong_english) > 0 else None,
    )


def order_rules(rules: Iterable[GlossaryRule]) -> list[GlossaryRule]:
    """
    Longest native term first (rule 6). Entries with the same native term (allowed: they differ in English term) come next to each other,
    ordered by English term and then entry id, so the order never depends on load order.
    """
    return sorted(rules, key=lambda r: (-len(r.native_form), r.native_form, r.english_term.casefold(), r.entry_id))


@dataclass(frozen=True)
class ItemOutcome:
    text: str
    status: Literal["ok", "needs_review"]
    corrected: bool
    actions: list[GlossaryAction]


def apply_rules(rules: Sequence[GlossaryRule], *, source_text: str, output_text: str, mode: Literal["flag", "replace"]) -> ItemOutcome:
    """
    Apply the rules (already ordered by `order_rules`) to one item, plan 6.4 rules 1 to 6.

    A stretch of the source that a longer term matched is masked before the shorter terms look at it, so "farmer" does not also count as
    "farming" just because one word starts with the other. Entries with the same native term are one group: they all look at the same
    unmasked source and the stretch is masked only after the whole group has had its turn. One entry acts at most once per item.
    """
    source = match_form(source_text)
    state = _ItemState(text=output_text)
    for native_form, group_iter in groupby(rules, key=lambda r: r.native_form):
        if len(native_form) == 0:
            continue
        spans = _native_spans(source, native_form)
        if len(spans) == 0:
            continue                                                                    # rule 1: the entries do not apply
        for rule in group_iter:
            _apply_rule(rule, state, matches=len(spans), mode=mode)
        for start, end in spans:
            source = source[:start] + _MASK * (end - start) + source[end:]
    return ItemOutcome(text=state.text, status=state.status, corrected=state.corrected, actions=state.actions)


@dataclass
class _ItemState:
    text: str
    status: Literal["ok", "needs_review"] = "ok"
    corrected: bool = False
    actions: list[GlossaryAction] = field(default_factory=list)


def _apply_rule(rule: GlossaryRule, state: _ItemState, *, matches: int, mode: Literal["flag", "replace"]) -> None:
    """Rules 2 to 5 for one entry that applies; `matches` is how many times its native term is in the source."""
    if rule.right_pattern.search(state.text) is not None:
        return                                                                          # rule 2: already right
    wrong = rule.wrong_pattern.search(state.text) if rule.wrong_pattern is not None else None
    if wrong is None:                                                                   # rule 4 and rule 5
        state.status = "needs_review"
        state.actions.append(GlossaryAction(entry_id=rule.entry_id, term=rule.english_term, action="flagged"))
    elif mode == "replace":                                                             # rule 3, replace
        state.text, first_from, first_to = _replace_wrong(state.text, wrong.re, rule.english_term, limit=matches)
        state.corrected = True
        state.actions.append(GlossaryAction(entry_id=rule.entry_id, term=rule.english_term, action="replaced",
                                            from_text=first_from, to_text=first_to))
    else:                                                                               # rule 3, flag
        state.status = "needs_review"
        state.actions.append(GlossaryAction(entry_id=rule.entry_id, term=rule.english_term, action="flagged", from_text=wrong.group(0)))


def _replace_wrong(text: str, wrong_pattern: re.Pattern[str], english_term: str, *, limit: int) -> tuple[str, str, str]:
    """Replace at most `limit` wrong words by the English term. Returns the new text and the first (from, to) pair."""
    first: list[tuple[str, str]] = []

    def substitute(match: re.Match[str]) -> str:
        replacement = _capitalise_like(english_term, match.group(0))
        if len(first) == 0:
            first.append((match.group(0), replacement))
        return replacement

    return wrong_pattern.sub(substitute, text, count=limit), first[0][0], first[0][1]
