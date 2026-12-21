"""Fakes for the Google provider tests: an async client that records calls and plays a script of answers and failures."""
from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa


def echo_upper(contents: Sequence[str]) -> list[str]:
    """The default fake translation: a visible, deterministic change of every text."""
    return [f"T:{text}" for text in contents]


def response_of(texts: Sequence[str]) -> SimpleNamespace:
    """Shaped like TranslateTextResponse: `.translations[i].translated_text`."""
    return SimpleNamespace(translations=[SimpleNamespace(translated_text=text) for text in texts])


def detection_of(guesses: Sequence[tuple[str, float]]) -> SimpleNamespace:
    """Shaped like DetectLanguageResponse: `.languages[i].language_code` and `.confidence`."""
    return SimpleNamespace(languages=[SimpleNamespace(language_code=code, confidence=confidence) for code, confidence in guesses])


def kannada_and_hindi(kwargs: dict[str, Any]) -> list[tuple[str, float]]:
    """The default fake detection: Kannada very likely, Hindi unlikely."""
    return [("kn", 0.9), ("hi", 0.05)]


@dataclass
class FakeTransport:
    closed: int = 0

    async def close(self) -> None:
        self.closed += 1


@dataclass
class FakeClient:
    """
    `script` holds one item per call, consumed in order: an exception instance (raised), a list of strings (returned as the
    translations), the function `echo_upper` (answer this call normally) or a callable taking the kwargs (returning a list of
    strings or an exception to raise). When the script is exhausted every call is answered with `echo_upper`.
    """

    script: list[Any] = field(default_factory=list)
    calls: list[dict[str, Any]] = field(default_factory=list)
    detect_script: list[Any] = field(default_factory=list)       # like `script`, for detect_language: guesses as (code, confidence) pairs
    detect_calls: list[dict[str, Any]] = field(default_factory=list)
    transport: FakeTransport = field(default_factory=FakeTransport)

    async def translate_text(self, **kwargs: Any) -> SimpleNamespace:
        self.calls.append(kwargs)
        step: Any = self.script.pop(0) if len(self.script) > 0 else echo_upper
        if step is echo_upper:
            step = echo_upper(kwargs["contents"])
        elif callable(step):
            step = step(kwargs)
        if isinstance(step, BaseException):
            raise step
        return response_of(step)

    async def detect_language(self, **kwargs: Any) -> SimpleNamespace:
        self.detect_calls.append(kwargs)
        step: Any = self.detect_script.pop(0) if len(self.detect_script) > 0 else kannada_and_hindi
        if callable(step) and not isinstance(step, BaseException):
            step = step(kwargs)
        if isinstance(step, BaseException):
            raise step
        return detection_of(step)


class SleepRecorder:
    """Stands in for the backoff sleep: records the delays and returns at once."""

    def __init__(self) -> None:
        self.delays: list[float] = []

    async def __call__(self, seconds: float) -> None:
        self.delays.append(seconds)


def synthetic_key_file(path, marker: str = "synthetic-key-marker") -> str:
    """Write a service account key file with a freshly generated throwaway RSA key. Returns the path."""
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()).decode()
    path.write_text(json.dumps({
        "type": "service_account",
        "project_id": "synthetic-project",
        "private_key_id": marker,
        "private_key": pem,
        "client_email": "synthetic@synthetic-project.iam.gserviceaccount.com",
        "client_id": "1",
        "token_uri": "https://oauth2.googleapis.com/token",
    }))
    return str(path)
