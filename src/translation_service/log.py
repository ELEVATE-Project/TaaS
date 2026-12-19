"""
Structured logging with structlog. One JSON object per line (LOG_FORMAT=json) or a readable console line, for our own events and
for the standard library loggers (uvicorn, sqlalchemy, ...) alike, so a log shipper sees a single format.

Request text, tokens and credentials must never reach a log line. The `redact` processor is the last defence: whatever a caller
passes as an event field, a field whose name says it holds content or a secret is replaced by '[redacted]'. The only exception is
LOG_PAYLOADS=true (refused by the settings in production), which lets text, texts, items and payload through for debugging with
synthetic data. Tokens, authorization headers, passwords and the like are never let through.
"""
from __future__ import annotations

import logging
import re
import sys
from typing import Any

import structlog
from structlog.typing import EventDict, Processor

from translation_service.config import Settings

REDACTED = "[redacted]"

# A field is judged by the words of its name ('request_text' has the word 'text'; 'max_tokens' has none of these words).
CONTENT_WORDS = frozenset({"text", "texts", "items", "body", "payload"})
SECRET_WORDS = frozenset({"token", "authorization", "password", "secret", "key", "credentials"})
DEBUG_PAYLOAD_WORDS = frozenset({"text", "texts", "items", "payload"})   # LOG_PAYLOADS lets these through, never a secret and never a body

HANDLER_MARK = "_taas_handler"
QUIET_LOGGERS = ("httpx", "httpcore", "asyncio")
UVICORN_LOGGERS = ("uvicorn", "uvicorn.error", "uvicorn.access")
_MAX_NESTING = 5
_CAMEL_BOUNDARY = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")
_NOT_WORD = re.compile(r"[^a-z0-9]+")


def _words(key: str) -> set[str]:
    return {word for word in _NOT_WORD.split(_CAMEL_BOUNDARY.sub("_", key).lower()) if len(word) > 0}


def _is_count(value: Any) -> bool:
    """A number or flag under a content-like name ('items': 3, 'failed_items': 0) says how much, not what: it is safe to keep."""
    return value is None or isinstance(value, (bool, int, float))


def _redact_value(key: str, value: Any, allow_payloads: bool, depth: int) -> Any:
    words = _words(key)
    if len(words & SECRET_WORDS) > 0:
        return REDACTED
    content = words & CONTENT_WORDS
    if len(content) > 0 and not _is_count(value):
        if allow_payloads and content <= DEBUG_PAYLOAD_WORDS:
            return _redact_nested(value, allow_payloads, depth)    # a secret inside the payload is still hidden
        return REDACTED
    return _redact_nested(value, allow_payloads, depth)


def _redact_nested(value: Any, allow_payloads: bool, depth: int) -> Any:
    if depth >= _MAX_NESTING:
        return value
    if isinstance(value, dict):
        return {k: _redact_value(str(k), v, allow_payloads, depth + 1) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_redact_nested(v, allow_payloads, depth + 1) for v in value]
    return value


def make_redactor(allow_payloads: bool) -> Processor:
    """A structlog processor that blanks sensitive fields (see the module docstring). Applies to nested dictionaries too."""
    def redact(_logger: Any, _method: str, event_dict: EventDict) -> EventDict:
        for key in list(event_dict):
            if key == "event":
                continue
            event_dict[key] = _redact_value(str(key), event_dict[key], allow_payloads, 0)
        return event_dict
    return redact


def _shared_processors(allow_payloads: bool) -> list[Processor]:
    return [
        structlog.contextvars.merge_contextvars,
        structlog.stdlib.add_log_level,
        structlog.stdlib.add_logger_name,
        structlog.processors.TimeStamper(fmt="iso", utc=True),
        make_redactor(allow_payloads),
    ]


def _remove_our_handlers(root: logging.Logger) -> None:
    for handler in list(root.handlers):
        if getattr(handler, HANDLER_MARK, False):
            root.removeHandler(handler)


def configure_logging(settings: Settings) -> None:
    """Route structlog and the standard library through one handler. A second call replaces that handler."""
    allow_payloads = settings.LOG_PAYLOADS
    shared = _shared_processors(allow_payloads)
    renderer: Processor
    if settings.LOG_FORMAT == "json":
        renderer = structlog.processors.JSONRenderer(sort_keys=True, ensure_ascii=False)
    else:
        renderer = structlog.dev.ConsoleRenderer(colors=False)

    structlog.configure(
        processors=[structlog.stdlib.filter_by_level, *shared, structlog.stdlib.ProcessorFormatter.wrap_for_formatter],
        wrapper_class=structlog.stdlib.BoundLogger,
        logger_factory=structlog.stdlib.LoggerFactory(),
        cache_logger_on_first_use=False,
    )

    formatter = structlog.stdlib.ProcessorFormatter(
        foreign_pre_chain=shared,
        processors=[
            structlog.stdlib.ProcessorFormatter.remove_processors_meta,
            structlog.processors.format_exc_info,
            renderer,
        ],
    )
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(formatter)
    setattr(handler, HANDLER_MARK, True)

    root = logging.getLogger()
    _remove_our_handlers(root)
    root.addHandler(handler)
    root.setLevel(getattr(logging, settings.LOG_LEVEL))

    # uvicorn installs its own handlers and does not propagate: hand its records to ours so they are one format and redacted too
    for name in UVICORN_LOGGERS:
        logger = logging.getLogger(name)
        logger.handlers.clear()
        logger.propagate = True
    for name in QUIET_LOGGERS:
        logging.getLogger(name).setLevel(logging.WARNING)


def get_logger(name: str | None = None) -> Any:
    """A structlog logger. Bind fields with `.bind(...)`; never pass request text, tokens or provider response bodies."""
    return structlog.stdlib.get_logger(name)


def bind_context(**fields: Any) -> None:
    """Add fields (for example tenant_id) to every following log line of the current request."""
    structlog.contextvars.bind_contextvars(**fields)


def clear_context() -> None:
    structlog.contextvars.clear_contextvars()
