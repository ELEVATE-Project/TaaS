"""
Settings of the service: every value comes from the environment (or a local .env file), is validated once at startup, and a
wrong value stops the service with a message that names the variable. Secrets are SecretStr and never printed.

Lists are written as comma separated text in the environment; the parsed form is on the matching property
(`allowed_providers`, `bhashini_translation_models`, ...).
"""
from __future__ import annotations

import os
from typing import Literal
from urllib.parse import urlsplit

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

KNOWN_PROVIDERS = ("bhashini", "google")
BHASHINI_DEFAULT_TRANSLATION_MODELS = (
    "bhashini/bodhan/Indic-trans-v4,ai4bharat/indictrans-v2-all-gpu--t4,bhashini/iiith/nmt-all"
)
BHASHINI_DEFAULT_TRANSLITERATION_MODELS = "ai4bharat/indicxlit--cpu-fsv2"
# the first one is the recommended model; none of the three is reliable on its own (see docs/providers.md)
BHASHINI_DEFAULT_DETECTION_MODELS = (
    "bhashini/iiiith/indic-lang-detection-all,bhashini/indic-lang-detection-all,bhashini/indic/tld"
)
GOOGLE_DEFAULT_DETECTION_MODELS = "language-detection/default"


def split_list(text: str) -> tuple[str, ...]:
    """'a, b,,c' -> ('a', 'b', 'c'): trimmed, empty parts dropped, order kept, duplicates removed."""
    seen: list = []
    for part in text.split(","):
        item = part.strip()
        if len(item) > 0 and item not in seen:
            seen.append(item)
    return tuple(seen)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore", case_sensitive=True,
                                      hide_input_in_errors=True)    # a validation error must never print an environment value

    # ---- service
    ENV: Literal["local", "dev", "prod"] = "local"
    LOG_LEVEL: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    LOG_FORMAT: Literal["json", "console"] = "json"
    LOG_PAYLOADS: bool = False                      # development only: log request texts. Refused when ENV=prod.

    # ---- database
    DATABASE_URL: str = Field(min_length=1)         # postgresql+asyncpg://user:pass@host:5432/db
    DATABASE_POOL_MIN_SIZE: int = 1
    DATABASE_POOL_MAX_SIZE: int = 10

    # ---- providers and defaults
    ALLOWED_PROVIDERS: str = "bhashini"
    DEFAULT_TRANSLATION_PROVIDER: str = ""          # empty: a request must name provider and model itself
    DEFAULT_TRANSLATION_MODEL: str = ""
    DEFAULT_TRANSLITERATION_PROVIDER: str = ""
    DEFAULT_TRANSLITERATION_MODEL: str = ""
    DEFAULT_DETECTION_PROVIDER: str = ""
    DEFAULT_DETECTION_MODEL: str = ""

    BHASHINI_TOKEN: SecretStr = Field(default=SecretStr(""), repr=False)
    BHASHINI_URL: str = "https://dhruva-api.bhashini.gov.in/services/inference/pipeline"
    BHASHINI_TIMEOUT_SECONDS: float = 60.0
    BHASHINI_MAX_RETRIES: int = 3
    BHASHINI_MAX_BATCH_SIZE: int = 10
    BHASHINI_TRANSLATION_MODELS: str = BHASHINI_DEFAULT_TRANSLATION_MODELS
    BHASHINI_TRANSLITERATION_MODELS: str = BHASHINI_DEFAULT_TRANSLITERATION_MODELS
    BHASHINI_DETECTION_MODELS: str = BHASHINI_DEFAULT_DETECTION_MODELS

    GOOGLE_PROJECT_ID: str = ""
    GOOGLE_LOCATION: str = "global"
    GOOGLE_APPLICATION_CREDENTIALS: str = ""        # path of the service account key file; never its content
    GOOGLE_TRANSLATION_MODELS: str = "general/nmt"
    GOOGLE_TRANSLITERATION_MODELS: str = ""         # empty until a transliteration model is confirmed (spike S1)
    GOOGLE_DETECTION_MODELS: str = GOOGLE_DEFAULT_DETECTION_MODELS
    GOOGLE_MAX_BATCH_SIZE: int = 50
    GOOGLE_TIMEOUT_SECONDS: float = 60.0
    GOOGLE_MAX_RETRIES: int = 3

    # ---- limits
    MAX_ITEMS_PER_REQUEST: int = 200
    MAX_TEXT_CHARS: int = 5000
    # 200 items x 5000 Indic characters is 3 MB in UTF-8, and 6 MB when the client escapes non-ASCII
    MAX_REQUEST_BYTES: int = 8_388_608
    MAX_CONCURRENT_PROVIDER_CALLS: int = 8
    REQUEST_TIMEOUT_SECONDS: float = 120.0
    RATE_LIMIT_PER_MINUTE: int = 0                  # per calling service; 0 means off
    PROVIDER_RETRY_BACKOFF_SECONDS: float = 1.0

    # ---- compare (QA)
    ENABLE_COMPARE: bool = False
    COMPARE_MAX_ITEMS: int = 20
    COMPARE_MAX_TARGETS: int = 4

    # ---- request log
    REQUEST_LOG_DB: bool = True
    REQUEST_LOG_RETENTION_DAYS: int = 90

    # ---- glossary
    GLOSSARY_MAX_TERM_CHARS: int = 100
    GLOSSARY_EXPORT_MAX_ROWS: int = 5000
    GLOSSARY_CACHE_SECONDS: int = 60

    # ------------------------------------------------------------------ parsed lists
    @property
    def allowed_providers(self) -> tuple[str, ...]:
        return split_list(self.ALLOWED_PROVIDERS)

    @property
    def bhashini_translation_models(self) -> tuple[str, ...]:
        return split_list(self.BHASHINI_TRANSLATION_MODELS)

    @property
    def bhashini_transliteration_models(self) -> tuple[str, ...]:
        return split_list(self.BHASHINI_TRANSLITERATION_MODELS)

    @property
    def bhashini_detection_models(self) -> tuple[str, ...]:
        return split_list(self.BHASHINI_DETECTION_MODELS)

    @property
    def google_detection_models(self) -> tuple[str, ...]:
        return split_list(self.GOOGLE_DETECTION_MODELS)

    @property
    def google_translation_models(self) -> tuple[str, ...]:
        return split_list(self.GOOGLE_TRANSLATION_MODELS)

    @property
    def google_transliteration_models(self) -> tuple[str, ...]:
        return split_list(self.GOOGLE_TRANSLITERATION_MODELS)

    # ------------------------------------------------------------------ validation (fail fast, name the variable)
    @field_validator(
        "DATABASE_POOL_MIN_SIZE", "DATABASE_POOL_MAX_SIZE", "BHASHINI_MAX_BATCH_SIZE", "GOOGLE_MAX_BATCH_SIZE",
        "MAX_ITEMS_PER_REQUEST", "MAX_TEXT_CHARS", "MAX_REQUEST_BYTES", "MAX_CONCURRENT_PROVIDER_CALLS",
        "REQUEST_LOG_RETENTION_DAYS", "GLOSSARY_MAX_TERM_CHARS", "GLOSSARY_EXPORT_MAX_ROWS", "COMPARE_MAX_ITEMS",
        "COMPARE_MAX_TARGETS",
    )
    @classmethod
    def _positive_int(cls, value: int, info) -> int:
        if value < 1:
            raise ValueError(f"{info.field_name} must be at least 1, got {value}")
        return value

    @field_validator("BHASHINI_MAX_RETRIES", "GOOGLE_MAX_RETRIES", "RATE_LIMIT_PER_MINUTE", "GLOSSARY_CACHE_SECONDS")
    @classmethod
    def _non_negative_int(cls, value: int, info) -> int:
        if value < 0:
            raise ValueError(f"{info.field_name} must be 0 or more, got {value}")
        return value

    @field_validator("BHASHINI_TIMEOUT_SECONDS", "GOOGLE_TIMEOUT_SECONDS", "REQUEST_TIMEOUT_SECONDS")
    @classmethod
    def _positive_seconds(cls, value: float, info) -> float:
        if not (value > 0) or value == float("inf"):
            raise ValueError(f"{info.field_name} must be a positive number of seconds, got {value}")
        return value

    @field_validator("PROVIDER_RETRY_BACKOFF_SECONDS")
    @classmethod
    def _non_negative_seconds(cls, value: float, info) -> float:
        if value < 0 or value == float("inf"):
            raise ValueError(f"{info.field_name} must be 0 or more, got {value}")
        return value

    @model_validator(mode="after")
    def _check_whole_configuration(self) -> Settings:
        if not self.DATABASE_URL.startswith("postgresql+asyncpg://"):
            raise ValueError("DATABASE_URL must start with postgresql+asyncpg:// (the service uses the asyncpg driver)")
        if self.DATABASE_POOL_MIN_SIZE > self.DATABASE_POOL_MAX_SIZE:
            raise ValueError(
                f"DATABASE_POOL_MIN_SIZE ({self.DATABASE_POOL_MIN_SIZE}) must not exceed "
                f"DATABASE_POOL_MAX_SIZE ({self.DATABASE_POOL_MAX_SIZE})")
        if self.BHASHINI_TIMEOUT_SECONDS > self.REQUEST_TIMEOUT_SECONDS or self.GOOGLE_TIMEOUT_SECONDS > self.REQUEST_TIMEOUT_SECONDS:
            raise ValueError("BHASHINI_TIMEOUT_SECONDS and GOOGLE_TIMEOUT_SECONDS must not exceed REQUEST_TIMEOUT_SECONDS "
                             "(the request deadline would cancel a single provider call before its own timeout)")
        if self.LOG_PAYLOADS and self.ENV == "prod":
            raise ValueError("LOG_PAYLOADS must be false when ENV=prod (request texts would be written to the logs)")

        providers = self.allowed_providers
        if len(providers) == 0:
            raise ValueError("ALLOWED_PROVIDERS must name at least one provider (known: " + ", ".join(KNOWN_PROVIDERS) + ")")
        unknown = [p for p in providers if p not in KNOWN_PROVIDERS]
        if len(unknown) > 0:
            raise ValueError(
                f"ALLOWED_PROVIDERS has unknown provider(s) {', '.join(unknown)}; known: {', '.join(KNOWN_PROVIDERS)}")

        if "bhashini" in providers:
            if len(self.BHASHINI_TOKEN.get_secret_value().strip()) == 0:
                raise ValueError("BHASHINI_TOKEN is required when bhashini is in ALLOWED_PROVIDERS")
            parts = urlsplit(self.BHASHINI_URL.strip())
            if parts.scheme.lower() != "https" or parts.hostname is None:
                raise ValueError("BHASHINI_URL must be an https:// URL")
            if len(self.bhashini_translation_models) == 0 and len(self.bhashini_transliteration_models) == 0:
                raise ValueError(
                    "BHASHINI_TRANSLATION_MODELS and BHASHINI_TRANSLITERATION_MODELS must not both be empty")
        if "google" in providers:
            if len(self.GOOGLE_PROJECT_ID.strip()) == 0:
                raise ValueError("GOOGLE_PROJECT_ID is required when google is in ALLOWED_PROVIDERS")
            if len(self.GOOGLE_LOCATION.strip()) == 0:
                raise ValueError("GOOGLE_LOCATION must not be empty")
            path = self.GOOGLE_APPLICATION_CREDENTIALS.strip()
            if len(path) == 0:
                raise ValueError("GOOGLE_APPLICATION_CREDENTIALS (the path of the service account key file) is required "
                                 "when google is in ALLOWED_PROVIDERS")
            if not os.path.isfile(path):
                raise ValueError("GOOGLE_APPLICATION_CREDENTIALS does not point to an existing file")
            if len(self.google_translation_models) == 0 and len(self.google_transliteration_models) == 0:
                raise ValueError("GOOGLE_TRANSLATION_MODELS and GOOGLE_TRANSLITERATION_MODELS must not both be empty")

        for task, provider, model in (
            ("TRANSLATION", self.DEFAULT_TRANSLATION_PROVIDER, self.DEFAULT_TRANSLATION_MODEL),
            ("TRANSLITERATION", self.DEFAULT_TRANSLITERATION_PROVIDER, self.DEFAULT_TRANSLITERATION_MODEL),
            ("DETECTION", self.DEFAULT_DETECTION_PROVIDER, self.DEFAULT_DETECTION_MODEL),
        ):
            provider, model = provider.strip(), model.strip()
            if (len(provider) == 0) != (len(model) == 0):
                raise ValueError(f"DEFAULT_{task}_PROVIDER and DEFAULT_{task}_MODEL must be set together or not at all")
            if len(provider) == 0:
                continue
            if provider not in providers:
                raise ValueError(f"DEFAULT_{task}_PROVIDER {provider!r} is not in ALLOWED_PROVIDERS")
            if model not in self.models_for(provider, task.lower()):
                raise ValueError(f"DEFAULT_{task}_MODEL {model!r} is not an allowed {task.lower()} model of {provider}")
        return self

    # ------------------------------------------------------------------ helpers
    def models_for(self, provider: str, task: str) -> tuple[str, ...]:
        """The allowed model names of a provider for 'translation', 'transliteration' or 'detection'."""
        if provider == "bhashini":
            by_task = {"translation": self.bhashini_translation_models, "transliteration": self.bhashini_transliteration_models,
                       "detection": self.bhashini_detection_models}
            return by_task.get(task, ())
        if provider == "google":
            by_task = {"translation": self.google_translation_models, "transliteration": self.google_transliteration_models,
                       "detection": self.google_detection_models}
            return by_task.get(task, ())
        return ()

    def default_for(self, task: str) -> tuple[str, str] | None:
        """(provider, model) configured as the default of 'translation', 'transliteration' or 'detection', or None when there is none."""
        pairs = {
            "translation": (self.DEFAULT_TRANSLATION_PROVIDER, self.DEFAULT_TRANSLATION_MODEL),
            "transliteration": (self.DEFAULT_TRANSLITERATION_PROVIDER, self.DEFAULT_TRANSLITERATION_MODEL),
            "detection": (self.DEFAULT_DETECTION_PROVIDER, self.DEFAULT_DETECTION_MODEL),
        }
        provider, model = pairs[task]
        if len(provider.strip()) == 0:
            return None
        return provider.strip(), model.strip()


def load_settings() -> Settings:
    """Settings from the environment. Raises pydantic.ValidationError naming the offending variable(s)."""
    return Settings()  # type: ignore[call-arg]
