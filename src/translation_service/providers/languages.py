"""
Languages that each Bhashini model accepts. The API uses the Bhashini codes ('kn', 'hi', 'mr', ...), so there is no mapping, only
the sets: a code that is not in the set of a model is simply not supported by it.

The sets come from Bhashini's model catalogue. A model that is allowed by the configuration but has no entry here is a configuration
error (see providers/registry.py): the service refuses to start rather than guess which languages the model has.
"""
from __future__ import annotations

# ai4bharat/IndicTrans2 (the Indic-trans-v4 deployment of Bodhan and the ai4bharat GPU one): 19 languages
_INDICTRANS = frozenset({
    "en", "gom", "gu", "sa", "te", "mr", "hi", "or", "mni", "ml", "as", "doi", "sat", "ta", "sd", "bn", "ks", "kn", "ne",
})

# IIIT Hyderabad nmt-all: the 25 main codes of the catalogue, plus the languages written as plain three letter codes
_IIITH_NMT_ALL = frozenset({
    "hi", "en", "as", "bn", "bho", "brx", "doi", "gom", "gu", "kn", "ks", "mai", "ml", "mr", "mni", "ne", "or", "pa", "sa", "sat",
    "sd", "ta", "tu", "te", "ur",
    "awa", "bra", "mag", "kha", "lus",
})

# ai4bharat IndicXlit (transliteration): any pair of these 24 languages
_INDICXLIT = frozenset({
    "en", "gom", "gu", "sa", "te", "mr", "hi", "or", "mni", "ml", "as", "doi", "sat", "ta", "sd", "bn", "ks", "kn", "ne",
    "pa", "mai", "ur", "si", "brx",
})

LANGUAGES_BY_MODEL: dict[str, frozenset[str]] = {
    "bhashini/bodhan/Indic-trans-v4": _INDICTRANS,
    "ai4bharat/indictrans-v2-all-gpu--t4": _INDICTRANS,
    "bhashini/iiith/nmt-all": _IIITH_NMT_ALL,
    "ai4bharat/indicxlit--cpu-fsv2": _INDICXLIT,
}


def languages_of(model: str) -> frozenset[str] | None:
    """The language codes of a Bhashini model, or None when the model is not in the table."""
    return LANGUAGES_BY_MODEL.get(model)


def supports_language(model: str, code: str) -> bool:
    """Whether the model knows the code. An unknown model or an unknown code is simply not supported."""
    languages = languages_of(model)
    return languages is not None and code in languages


def supports_pair(model: str, source: str, target: str) -> bool:
    """Whether the model can go from source to target: both codes are known to it and they differ."""
    return source != target and supports_language(model, source) and supports_language(model, target)
