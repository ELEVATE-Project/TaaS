"""
Shared request and response models of the public API (translate and transliterate). Compare and glossary keep their own models next to
their routes. These are the contract the analytics-service client is written against: change them only together with docs/openapi.json.
"""
from __future__ import annotations

import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from translation_service.errors import ERROR_KINDS

_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
LANGUAGE_CODE = re.compile(r"[A-Za-z]{2,3}(-[A-Za-z0-9]{2,8}){0,3}")
MAX_LANGUAGE_CODE_CHARS = 35
# provider names and model ids: no spaces, no control characters
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/:+-]*")
# zero-width characters: legitimate inside Indic words, never a text on their own
_INVISIBLE = {0x200B, 0x200C, 0x200D, 0x2060, 0xFEFF}


def is_language_code(value: str) -> bool:
    """'kn', 'hi', 'en-IN' ...: an API language code. fullmatch (so a trailing newline is refused) and a length cap."""
    return len(value) <= MAX_LANGUAGE_CODE_CHARS and LANGUAGE_CODE.fullmatch(value) is not None


def _valid_unicode(value: str) -> bool:
    """False for lone surrogates: they pass stdlib json parsing but cannot be encoded to UTF-8 (logging, storage, providers break)."""
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True

ItemStatus = Literal["ok", "failed", "needs_review"]
GlossaryMode = Literal["off", "flag", "replace"]
MAX_TOP_K = 5


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Item(StrictModel):
    """One text to process. `id` is chosen by the caller and echoed back (for example '<submission id>:<sequence>')."""
    id: str = Field(min_length=1, max_length=200)
    text: str

    @field_validator("id")
    @classmethod
    def _id_clean(cls, value: str) -> str:
        if _CONTROL.search(value) is not None or value != value.strip() or not _valid_unicode(value):
            raise ValueError("id must be valid text without control characters or leading or trailing spaces")
        return value

    @field_validator("text")
    @classmethod
    def _text_clean(cls, value: str) -> str:
        if not _valid_unicode(value):
            raise ValueError("text must be valid Unicode (no lone surrogate characters)")
        if len("".join(ch for ch in value if ord(ch) not in _INVISIBLE).strip()) == 0:
            raise ValueError("text must not be empty")
        if _CONTROL.search(value) is not None:
            raise ValueError("text must not contain control characters")
        return value


class TraceInput(StrictModel):
    caller_trace_id: str | None = Field(default=None, min_length=1, max_length=200)

    @field_validator("caller_trace_id")
    @classmethod
    def _printable(cls, value: str | None) -> str | None:
        """Printable ASCII, not blank: it goes into logs and the request_log table (a NUL would make the row fail to insert)."""
        if value is not None and (len(value.strip()) == 0 or any(not 0x20 <= ord(char) <= 0x7E for char in value)):
            raise ValueError("caller_trace_id must be printable ASCII and not blank")
        return value


class TranslateOptions(StrictModel):
    glossary: GlossaryMode = "off"


class ProviderSelection(StrictModel):
    provider: str = Field(min_length=1, max_length=50, pattern=_NAME.pattern)
    model: str = Field(min_length=1, max_length=200, pattern=_NAME.pattern)


class _TaskRequest(StrictModel):
    """Fields shared by translate and transliterate. `provider` and `model` come together or not at all
    (then the service default of the task is used)."""
    provider: str | None = Field(default=None, min_length=1, max_length=50, pattern=_NAME.pattern)
    model: str | None = Field(default=None, min_length=1, max_length=200, pattern=_NAME.pattern)
    source_language: str
    target_language: str = "en"
    items: list[Item] = Field(min_length=1)
    trace: TraceInput | None = None

    @field_validator("source_language", "target_language")
    @classmethod
    def _language(cls, value: str) -> str:
        if not is_language_code(value):
            raise ValueError("must be a language code such as 'kn', 'hi' or 'mni'")
        return value

    @model_validator(mode="after")
    def _provider_and_model_together(self):
        if (self.provider is None) != (self.model is None):
            raise ValueError("provider and model must be given together")
        ids = [item.id for item in self.items]
        if len(set(ids)) != len(ids):
            raise ValueError("item ids must be unique within a request")
        return self


class TranslateRequest(_TaskRequest):
    options: TranslateOptions = Field(default_factory=TranslateOptions)


class TransliterateRequest(_TaskRequest):
    pass


class TransliterateTranslateRequest(_TaskRequest):
    """Romanized text (a language written in Latin letters) to another language, through the language's own script.

    `source_language` is the language of the text ('kn' for Kannada written as 'nanage shikshaka aagabeku'), never 'en'. `model` is the
    translation model and `transliteration_model` the one that spells the text in the language's own script; `provider`, `model` and
    `transliteration_model` come together or not at all (then the deployment's defaults for translation and transliteration are used)."""
    transliteration_model: str | None = Field(default=None, min_length=1, max_length=200, pattern=_NAME.pattern)
    options: TranslateOptions = Field(default_factory=TranslateOptions)

    @model_validator(mode="after")
    def _romanized_rules(self):
        if (self.provider is None) != (self.transliteration_model is None):
            raise ValueError("provider, model and transliteration_model must be given together")
        if self.source_language.lower() == "en":
            raise ValueError("source_language must be the language of the Romanized text (for example 'kn'), not 'en'")
        if self.source_language == self.target_language:
            raise ValueError("source_language and target_language must differ")
        return self


class DetectLanguageRequest(StrictModel):
    """The language of each text. `top_k` is how many guesses come back per text, best first (1 to 5)."""
    provider: str | None = Field(default=None, min_length=1, max_length=50, pattern=_NAME.pattern)
    model: str | None = Field(default=None, min_length=1, max_length=200, pattern=_NAME.pattern)
    items: list[Item] = Field(min_length=1)
    top_k: int = Field(default=1, ge=1, le=MAX_TOP_K)
    trace: TraceInput | None = None

    @model_validator(mode="after")
    def _rules(self):
        if (self.provider is None) != (self.model is None):
            raise ValueError("provider and model must be given together")
        ids = [item.id for item in self.items]
        if len(set(ids)) != len(ids):
            raise ValueError("item ids must be unique within a request")
        return self


class ItemError(StrictModel):
    kind: str
    message: str

    @field_validator("kind")
    @classmethod
    def _kind(cls, value: str) -> str:
        if value not in ERROR_KINDS:
            raise ValueError(f"kind must be one of {', '.join(ERROR_KINDS)}")
        return value


class GlossaryAction(StrictModel):
    entry_id: str
    term: str                                      # the English term of the entry
    action: Literal["replaced", "flagged"]
    from_text: str | None = Field(default=None, serialization_alias="from")    # the wrong word that was replaced
    to_text: str | None = Field(default=None, serialization_alias="to")


class ItemResult(StrictModel):
    id: str
    status: ItemStatus
    text: str | None = None                     # the output; present for ok and needs_review, absent for failed
    error: ItemError | None = None
    corrected: bool = False                        # the glossary changed the output
    glossary: list[GlossaryAction] = Field(default_factory=list)


class Usage(StrictModel):
    items: int
    chars: int
    failed: int


class GlossaryReport(StrictModel):
    version: str | None = None                  # latest update time of the entries that were in use
    applied: int = 0
    flagged: int = 0


class TaskResponse(StrictModel):
    request_id: str
    provider: str
    model: str
    source_language: str
    target_language: str
    results: list[ItemResult]
    usage: Usage
    glossary: GlossaryReport = Field(default_factory=GlossaryReport)


class TransliterateTranslateItemResult(ItemResult):
    """`text` is the translation; `transliterated_text` the spelling in the language's own script that it was made from (and that
    the glossary was matched against)."""
    transliterated_text: str | None = None


class TransliterateTranslateResponse(StrictModel):
    request_id: str
    provider: str
    model: str                                  # the translation model
    transliteration_model: str
    source_language: str
    target_language: str
    results: list[TransliterateTranslateItemResult]
    usage: Usage
    glossary: GlossaryReport = Field(default_factory=GlossaryReport)


class DetectedLanguage(StrictModel):
    language: str                               # the code the provider gave (lower case for Bhashini; Google's 'mni-Mtei' is 'mni')
    script: str | None = None                   # ISO 15924 ('Latn', 'Knda', ...): the provider's value, else guessed from the letters
    confidence: float = Field(ge=0.0, le=1.0)


class DetectionItemResult(StrictModel):
    id: str
    status: Literal["ok", "failed"]
    predictions: list[DetectedLanguage] | None = None      # best first; absent for failed
    error: ItemError | None = None


class DetectLanguageResponse(StrictModel):
    request_id: str
    provider: str
    model: str
    results: list[DetectionItemResult]
    usage: Usage
