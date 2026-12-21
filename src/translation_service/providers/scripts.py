"""
A local guess of the script a text is written in, from the Unicode blocks of its letters. No provider is called.

It is used where a language detector does not say the script itself (Google never does; Bhashini does not for every model), so that
a caller can tell Romanized Kannada ('Latn') from Kannada ('Knda') even when the language guess is uncertain. The answer is an ISO 15924
code: the script with the most letters in the text, or None when the text has no letter of a script in the table.
"""
from __future__ import annotations

import unicodedata

# (first code point, last code point, ISO 15924 code); the blocks of the scripts of India and the neighbours that matter here
_BLOCKS: tuple[tuple[int, int, str], ...] = (
    (0x0041, 0x005A, "Latn"), (0x0061, 0x007A, "Latn"), (0x00C0, 0x024F, "Latn"), (0x1E00, 0x1EFF, "Latn"),
    (0x0600, 0x06FF, "Arab"), (0x0750, 0x077F, "Arab"), (0xFB50, 0xFDFF, "Arab"), (0xFE70, 0xFEFF, "Arab"),
    (0x0900, 0x097F, "Deva"), (0xA8E0, 0xA8FF, "Deva"),
    (0x0980, 0x09FF, "Beng"),
    (0x0A00, 0x0A7F, "Guru"),
    (0x0A80, 0x0AFF, "Gujr"),
    (0x0B00, 0x0B7F, "Orya"),
    (0x0B80, 0x0BFF, "Taml"),
    (0x0C00, 0x0C7F, "Telu"),
    (0x0C80, 0x0CFF, "Knda"),
    (0x0D00, 0x0D7F, "Mlym"),
    (0x0D80, 0x0DFF, "Sinh"),
    (0x1C50, 0x1C7F, "Olck"),
    (0xABC0, 0xABFF, "Mtei"), (0xAAE0, 0xAAFF, "Mtei"),
)


def script_of_char(char: str) -> str | None:
    code = ord(char)
    for first, last, script in _BLOCKS:
        if first <= code <= last:
            # digits and punctuation inside a block (for example the Devanagari danda) are not letters of the script
            return script if char.isalpha() or _is_combining_mark(char) else None
    return None


def _is_combining_mark(char: str) -> bool:
    return unicodedata.category(char).startswith("M")


def detect_script(text: str) -> str | None:
    """The ISO 15924 code of the script that most letters of the text belong to; ties go to the script seen first. None when no
    letter belongs to a known script (digits, punctuation, emoji, an unlisted script)."""
    counts: dict[str, int] = {}
    for char in text:
        script = script_of_char(char)
        if script is not None:
            counts[script] = counts.get(script, 0) + 1
    if len(counts) == 0:
        return None
    return max(counts, key=lambda script: counts[script])    # max keeps the first of equal counts: dict order is first-seen order
