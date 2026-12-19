"""
Validation of glossary terms at the boundary (plan 6.2). Pure functions; the messages name the field and the rule, never the value, so a
pasted answer cannot end up in a response or a log.
"""
from __future__ import annotations

import unicodedata
from collections.abc import Sequence

from translation_service.glossary.languages import ENGLISH_CODE, is_entry_language
from translation_service.glossary.matching import match_form, word_pattern

MAX_WORD_LIST_ITEMS = 20
_JOINERS = ("‌", "‍")                       # legitimate inside Indic words, so allowed at the edges too
_REJECTED_CATEGORIES = ("Cc", "Zl", "Zp")             # control characters and line or paragraph separators


def is_noncharacter(char: str) -> bool:
    """U+FDD0 to U+FDEF and the last two code points of every plane: they make XML (so an xlsx file) ill-formed."""
    code = ord(char)
    return 0xFDD0 <= code <= 0xFDEF or (code & 0xFFFE) == 0xFFFE


def has_unstorable_character(text: str) -> bool:
    """A lone surrogate (it cannot be encoded as UTF-8, so it would be a 500 at the database) or a noncharacter."""
    return any(unicodedata.category(char) == "Cs" or is_noncharacter(char) for char in text)


class InvalidEntry(ValueError):
    """An entry field is not acceptable. The message is safe to return: it never holds the value."""


def clean_term(value: str, field: str, max_chars: int) -> str:
    """
    Trim a term and check it. Zero width joiners are allowed inside a term (Indic scripts need them), but not as invisible padding at its
    edges: a term that only looks trimmed would never match and could not be told apart from the real one.
    """
    term = value.strip()
    if len(term) == 0:
        raise InvalidEntry(f"{field} must not be empty")
    if any(unicodedata.category(char) in _REJECTED_CATEGORIES for char in term):
        raise InvalidEntry(f"{field} must not contain control characters")
    if has_unstorable_character(term):
        raise InvalidEntry(f"{field} must not contain surrogate or noncharacter code points")
    for edge in (term[0], term[-1]):
        if unicodedata.category(edge) == "Cf" and edge not in _JOINERS:
            raise InvalidEntry(f"{field} must not start or end with an invisible character")
    if len(term) > max_chars:
        raise InvalidEntry(f"{field} must be at most {max_chars} characters")
    return term


def clean_english_term(value: str, max_chars: int) -> str:
    return clean_term(value, "english_term", max_chars)


def clean_native_term(value: str, max_chars: int) -> str:
    """NFC normalised, so the same word typed two ways is one entry. It must keep something to match once joiners are removed."""
    term = clean_term(unicodedata.normalize("NFC", value), "native_term", max_chars)
    if len(match_form(term)) == 0:
        raise InvalidEntry("native_term must contain more than joiner characters")
    return term


def clean_language(code: str) -> str:
    if code == ENGLISH_CODE:
        raise InvalidEntry("language must not be 'en': a native term is written in one of the other template languages")
    if not is_entry_language(code):
        raise InvalidEntry("language is not one of the Bhashini template languages")
    return code


def clean_word_list(values: Sequence[str], field: str, max_chars: int, english_term: str) -> list[str]:
    """
    A list of English words or phrases (`also_ok`, `wrong_english`): trimmed, at most 20, unique ignoring case, and none of them may
    contain the entry's own English term (such a word would make the output look right and so could never act).
    """
    if len(values) > MAX_WORD_LIST_ITEMS:
        raise InvalidEntry(f"{field} must have at most {MAX_WORD_LIST_ITEMS} items")
    own_term = word_pattern([english_term])
    cleaned: list[str] = []
    seen: set[str] = set()
    for value in values:
        word = clean_term(value, f"{field} item", max_chars)
        key = word.casefold()
        if key in seen:
            raise InvalidEntry(f"{field} must not repeat a word (case is ignored)")
        if own_term.search(word) is not None:
            raise InvalidEntry(f"{field} must not contain the english_term itself")
        seen.add(key)
        cleaned.append(word)
    return cleaned


def check_lists_do_not_overlap(also_ok: Sequence[str], wrong_english: Sequence[str]) -> None:
    ok = {word.casefold() for word in also_ok}
    if any(word.casefold() in ok for word in wrong_english):
        raise InvalidEntry("wrong_english must not repeat a word of also_ok")


def clean_query(value: str) -> str | None:
    """The `q` filter of a listing: trimmed, None when blank, and free of characters the database or a log line cannot take."""
    query = value.strip()
    if len(query) == 0:
        return None
    if any(unicodedata.category(char) == "Cc" for char in query):
        raise InvalidEntry("q must not contain control characters")
    if has_unstorable_character(query):
        raise InvalidEntry("q must not contain surrogate or noncharacter code points")
    return query
