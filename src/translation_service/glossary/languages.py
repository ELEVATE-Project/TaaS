"""
The languages of the Bhashini glossary template, in the template's column order with its exact header texts.

The list was checked character by character against the header row of the template file (`BHASHINI - GLOSSARY DATA TEMPLATE.xlsx`, sheet
`Sheet1`). `en` is the pivot column (the English term); the other 22 are the languages an entry can be written in.
"""
from __future__ import annotations

ENGLISH_CODE = "en"

TEMPLATE_HEADERS: tuple[str, ...] = (
    "en | English",
    "as | Assamese",
    "bn | Bengali",
    "brx | Bodo",
    "doi | Dogri",
    "gom | Konkani",
    "gu | Gujarati",
    "hi | Hindi",
    "kn | Kannada",
    "ks | Kashmiri",
    "mai | Maithili",
    "ml | Malayalam",
    "mni | Manipuri",
    "mr | Marathi",
    "ne | Nepali",
    "or | Odia",
    "pa | Punjabi",
    "sa | Sanskrit",
    "sat | Santali",
    "sd | Sindhi",
    "ta | Tamil",
    "te | Telugu",
    "ur | Urdu",
)

LANGUAGE_CODES: tuple[str, ...] = tuple(header.split(" | ")[0] for header in TEMPLATE_HEADERS)

# The columns an entry can be written in: every template language but English.
ENTRY_LANGUAGES: tuple[str, ...] = tuple(code for code in LANGUAGE_CODES if code != ENGLISH_CODE)

_HEADER_OF = dict(zip(LANGUAGE_CODES, TEMPLATE_HEADERS, strict=True))


def header_for(code: str) -> str:
    """The template header text of a language code (KeyError for a code that is not in the template)."""
    return _HEADER_OF[code]


def is_entry_language(code: str) -> bool:
    return code in ENTRY_LANGUAGES
