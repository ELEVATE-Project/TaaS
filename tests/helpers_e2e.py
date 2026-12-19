"""
Helpers of the black-box end to end tests (tests/test_e2e_*.py).

- `Env`: the real app (real auth, real glossary applier, real request log and middleware, real Bhashini adapter) on the scratch Postgres of
  the `pg` fixture. Only the HTTP transport of the provider is fake (`FakeBhashini`). Every response that goes through `Env.call` is
  checked against docs/openapi.json by `OpenApiChecker`; `Env.close` fails the test when a documented answer does not match its schema.
- `OpenApiChecker`: a small validator of the JSON Schema subset that docs/openapi.json uses (jsonschema is not a dependency).
- `parse_log_lines`: the JSON log lines of a captured stdout.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import inspect
import json
import re
import uuid
from collections.abc import Awaitable, Callable, Iterable, Sequence
from pathlib import Path
from typing import Any

import httpx

from tests.conftest import make_settings
from tests.helpers_auth import load_add_service
from tests.helpers_core import ok_body
from translation_service.limits import FixedWindowRateLimiter, RequestLimitsMiddleware
from translation_service.main import create_app
from translation_service.providers.bhashini import BhashiniProvider
from translation_service.providers.registry import ProviderRegistry

OPENAPI_PATH = Path(__file__).resolve().parent.parent / "docs" / "openapi.json"

TRANSLATE_MODEL = "bhashini/bodhan/Indic-trans-v4"
NMT_MODEL = "bhashini/iiith/nmt-all"
TRANSLITERATE_MODEL = "ai4bharat/indicxlit--cpu-fsv2"
FARMING = "ವ್ಯವಸಾಯ"           # Kannada for farming
HINDI_HELLO = "नमस्ते"


# ------------------------------------------------------------------------------------------------------------- OpenAPI checker
class SchemaError(Exception):
    pass


class OpenApiChecker:
    """Validates a response body against the schema that docs/openapi.json documents for its operation and status code."""

    def __init__(self, document: dict[str, Any] | None = None):
        self.document = document if document is not None else json.loads(OPENAPI_PATH.read_text(encoding="utf-8"))
        self._templates = [(self._pattern(path), path) for path in self.document["paths"]]

    @staticmethod
    def _pattern(template: str) -> re.Pattern[str]:
        return re.compile("^" + re.sub(r"\\\{[^}]+\\\}", "[^/]+", re.escape(template)) + "$")

    def operation(self, method: str, path: str) -> tuple[str, dict[str, Any]] | None:
        """(path template, operation) for a concrete path, or None when the document has no such operation."""
        for pattern, template in self._templates:
            if pattern.match(path):
                operation = self.document["paths"][template].get(method.lower())
                if operation is not None:
                    return template, operation
        return None

    def documented_statuses(self, method: str, path: str) -> set[int]:
        found = self.operation(method, path)
        return set() if found is None else {int(code) for code in found[1]["responses"]}

    def schema_for(self, method: str, path: str, status: int) -> dict[str, Any] | None:
        """The JSON schema of the documented answer; None when the status is not documented or has no JSON content."""
        found = self.operation(method, path)
        if found is None:
            return None
        response = found[1]["responses"].get(str(status))
        if response is None:
            return None
        return response.get("content", {}).get("application/json", {}).get("schema")

    def validate(self, schema: dict[str, Any], value: Any, where: str = "$") -> None:
        """Raises SchemaError naming the first place where `value` does not fit `schema`."""
        if "$ref" in schema:
            self.validate(self._resolve(schema["$ref"]), value, where)
            return
        if "oneOf" in schema:
            matching = 0
            errors = []
            for option in schema["oneOf"]:
                try:
                    self.validate(option, value, where)
                    matching += 1
                except SchemaError as exc:
                    errors.append(str(exc))
            if matching != 1:
                raise SchemaError(f"{where}: matches {matching} of the oneOf options, not exactly one ({'; '.join(errors)})")
            return
        if "anyOf" in schema:
            errors = []
            for option in schema["anyOf"]:
                try:
                    self.validate(option, value, where)
                    return
                except SchemaError as exc:
                    errors.append(str(exc))
            raise SchemaError(f"{where}: matches none of the anyOf options ({'; '.join(errors)})")
        kind = schema.get("type")
        if kind is not None and not self._is_type(kind, value):
            raise SchemaError(f"{where}: expected {kind}, got {type(value).__name__} ({_short(value)})")
        if "enum" in schema and value not in schema["enum"]:
            raise SchemaError(f"{where}: {_short(value)} is not one of {schema['enum']}")
        if isinstance(value, str):
            if "minLength" in schema and len(value) < schema["minLength"]:
                raise SchemaError(f"{where}: shorter than {schema['minLength']}")
            if "maxLength" in schema and len(value) > schema["maxLength"]:
                raise SchemaError(f"{where}: longer than {schema['maxLength']}")
            if "pattern" in schema and re.search(schema["pattern"], value) is None:
                raise SchemaError(f"{where}: {_short(value)} does not match the pattern {schema['pattern']}")
            self._check_format(schema.get("format"), value, where)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            if "minimum" in schema and value < schema["minimum"]:
                raise SchemaError(f"{where}: below the minimum {schema['minimum']}")
            if "maximum" in schema and value > schema["maximum"]:
                raise SchemaError(f"{where}: above the maximum {schema['maximum']}")
        if isinstance(value, list):
            if "minItems" in schema and len(value) < schema["minItems"]:
                raise SchemaError(f"{where}: fewer than {schema['minItems']} items")
            if "maxItems" in schema and len(value) > schema["maxItems"]:
                raise SchemaError(f"{where}: more than {schema['maxItems']} items")
            if "items" in schema:
                for index, element in enumerate(value):
                    self.validate(schema["items"], element, f"{where}[{index}]")
        if isinstance(value, dict):
            properties = schema.get("properties", {})
            for name in schema.get("required", []):
                if name not in value:
                    raise SchemaError(f"{where}: required property '{name}' is missing")
            extra = schema.get("additionalProperties")
            for name, member in value.items():
                if name in properties:
                    self.validate(properties[name], member, f"{where}.{name}")
                elif extra is False:
                    raise SchemaError(f"{where}: property '{name}' is not in the schema")
                elif isinstance(extra, dict):
                    self.validate(extra, member, f"{where}.{name}")

    def _resolve(self, ref: str) -> dict[str, Any]:
        assert ref.startswith("#/"), ref
        node: Any = self.document
        for part in ref[2:].split("/"):
            node = node[part]
        return node

    @staticmethod
    def _is_type(kind: str | list[str], value: Any) -> bool:
        if isinstance(kind, list):
            return any(OpenApiChecker._is_type(k, value) for k in kind)
        if kind == "object":
            return isinstance(value, dict)
        if kind == "array":
            return isinstance(value, list)
        if kind == "string":
            return isinstance(value, str)
        if kind == "boolean":
            return isinstance(value, bool)
        if kind == "integer":
            return isinstance(value, int) and not isinstance(value, bool)
        if kind == "number":
            return isinstance(value, (int, float)) and not isinstance(value, bool)
        if kind == "null":
            return value is None
        raise AssertionError(f"the checker does not know the type {kind!r}")

    @staticmethod
    def _check_format(name: str | None, value: str, where: str) -> None:
        if name == "uuid":
            try:
                uuid.UUID(value)
            except ValueError:
                raise SchemaError(f"{where}: {_short(value)} is not a uuid") from None
        elif name == "date-time":
            try:
                dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
            except ValueError:
                raise SchemaError(f"{where}: {_short(value)} is not a date-time") from None


def _short(value: Any) -> str:
    text = repr(value)
    return text if len(text) <= 60 else text[:57] + "..."


# ------------------------------------------------------------------------------------------------------------------ fake Bhashini
Hook = Callable[[dict[str, Any]], "httpx.Response | None | Awaitable[httpx.Response | None]"]


class FakeBhashini:
    """The HTTP side of Bhashini. By default every text is answered with its entry of `outputs`, else 'EN:<text>'. `hooks` run first, in
    order, and may answer a request themselves (return an httpx.Response, sync or awaitable) or return None to let the next one decide.
    Every parsed request body is kept in `requests`, the Authorization headers in `auth_headers`."""

    def __init__(self, outputs: dict[str, str] | None = None):
        self.outputs = dict(outputs or {})
        self.hooks: list[Hook] = []
        self.requests: list[dict[str, Any]] = []
        self.auth_headers: list[str | None] = []

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        self.requests.append(payload)
        self.auth_headers.append(request.headers.get("authorization"))
        for hook in self.hooks:
            answer = hook(payload)
            if inspect.isawaitable(answer):
                answer = await answer
            if answer is not None:
                return answer
        return httpx.Response(200, content=ok_body([self.outputs.get(text, f"EN:{text}") for text in texts_of(payload)]))

    @property
    def calls(self) -> int:
        return len(self.requests)

    def all_texts(self) -> list[str]:
        return [text for payload in self.requests for text in texts_of(payload)]


def texts_of(payload: dict[str, Any]) -> list[str]:
    return [entry["source"] for entry in payload["inputData"]["input"]]


def service_id_of(payload: dict[str, Any]) -> str:
    return payload["pipelineTasks"][0]["config"]["serviceId"]


def status_answer(status: int) -> httpx.Response:
    return httpx.Response(status, content=b"")


# ------------------------------------------------------------------------------------------------------------------------- env
class Env:
    """One running service with the tenants `mitra` and `katha` and the calling services `analytics` (mitra) and `other` (katha)."""

    def __init__(self, pg, app, bhashini: FakeBhashini, settings, checker: OpenApiChecker):
        self.pg = pg
        self.app = app
        self.bhashini = bhashini
        self.settings = settings
        self.checker = checker
        self.admin = load_add_service()
        self.tokens: dict[str, str] = {}
        self.service_ids: dict[str, uuid.UUID] = {}
        self.problems: list[str] = []
        self.undocumented: set[tuple[str, str, int]] = set()
        self.responses: list[httpx.Response] = []
        self.http = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")

    # ---------------------------------------------------------------- construction
    @classmethod
    async def start(cls, pg, *, bhashini: FakeBhashini | None = None, seed: bool = True, registry: ProviderRegistry | None = None,
                    sessionmaker=None, checker: OpenApiChecker | None = None, glossary_applier=None, **overrides) -> Env:
        fake = bhashini if bhashini is not None else FakeBhashini()
        base: dict[str, Any] = dict(REQUEST_LOG_DB=True, PROVIDER_RETRY_BACKOFF_SECONDS=0, BHASHINI_MAX_RETRIES=0)
        base.update(overrides)
        settings = make_settings(**base)
        if registry is None:
            registry = ProviderRegistry({"bhashini": BhashiniProvider(settings, transport=httpx.MockTransport(fake))})
        app = create_app(settings, sessionmaker=sessionmaker if sessionmaker is not None else pg.sessionmaker, registry=registry,
                         glossary_applier=glossary_applier)
        env = cls(pg, app, fake, settings, checker if checker is not None else _shared_checker())
        if seed:
            await env.seed()
        return env

    async def seed(self) -> None:
        await self.do(self.admin.create_tenant, "mitra", "Mitra")
        await self.do(self.admin.create_tenant, "katha", "Katha")
        _, self.tokens["analytics"] = await self.do(self.admin.create_service, "analytics", ["mitra"])
        _, self.tokens["other"] = await self.do(self.admin.create_service, "other", ["katha"])

    async def do(self, function, *args):
        """Run one of the functions of scripts/add_service.py in its own session, as the operator would."""
        async with self.pg.sessionmaker() as session:
            return await function(session, *args)

    async def close(self) -> None:
        await self.http.aclose()
        assert self.problems == [], "responses that do not match docs/openapi.json:\n" + "\n".join(self.problems)

    async def __aenter__(self) -> Env:
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        if exc_type is None:
            await self.close()
        else:
            await self.http.aclose()

    # ---------------------------------------------------------------- calling
    def headers(self, service: str = "analytics", tenant: str | None = "mitra", **extra: str) -> dict[str, str]:
        headers = dict(extra)
        if service is not None:
            headers["Authorization"] = f"Bearer {self.tokens[service]}"
        if tenant is not None:
            headers["X-Tenant-Id"] = tenant
        return headers

    async def call(self, method: str, path: str, *, service: str | None = "analytics", tenant: str | None = "mitra",
                   token: str | None = None,
                   headers: dict[str, str] | None = None, json: Any = None, content: Any = None, params: dict[str, Any] | None = None,
                   check: bool = True) -> httpx.Response:
        """An authenticated call (service/tenant pick the token and tenant; `token` overrides the token text; None service and token mean
        no Authorization header). The answer is checked against docs/openapi.json when `check` is true."""
        sent = {} if headers is None else dict(headers)
        if token is not None:
            sent["Authorization"] = f"Bearer {token}"
        elif service is not None:
            sent["Authorization"] = f"Bearer {self.tokens[service]}"
        if tenant is not None:
            sent["X-Tenant-Id"] = tenant
        response = await self.http.request(method, path, headers=sent, json=json, content=content, params=params)
        self.responses.append(response)
        if check:
            self.check(method, path, response)
        return response

    async def post(self, path: str, body: Any = None, **kwargs: Any) -> httpx.Response:
        return await self.call("POST", path, json=body, **kwargs)

    async def get(self, path: str, **kwargs: Any) -> httpx.Response:
        return await self.call("GET", path, **kwargs)

    async def patch(self, path: str, body: Any, **kwargs: Any) -> httpx.Response:
        return await self.call("PATCH", path, json=body, **kwargs)

    async def delete(self, path: str, **kwargs: Any) -> httpx.Response:
        return await self.call("DELETE", path, **kwargs)

    def check(self, method: str, path: str, response: httpx.Response) -> None:
        """Record a problem when the answer's status is documented with a JSON schema and the body does not fit it."""
        path_only = path.split("?")[0]
        status = response.status_code
        schema = self.checker.schema_for(method, path_only, status)
        if schema is None:
            if status not in self.checker.documented_statuses(method, path_only):
                self.undocumented.add((method, path_only, status))
                if status < 400:
                    self.problems.append(f"{method} {path_only} -> {status}: a success status the document does not list")
            return
        if "application/json" not in response.headers.get("content-type", ""):
            return
        body = response.json()
        try:
            self.checker.validate(schema, body)
        except SchemaError as exc:
            self.problems.append(f"{method} {path_only} -> {status}: {exc}")

    # ---------------------------------------------------------------- shortcuts
    async def translate(self, *texts: str, items: list[dict] | None = None, source: str = "kn", model: str = TRANSLATE_MODEL,
                        provider: str | None = "bhashini", glossary: str | None = None, **kwargs: Any) -> httpx.Response:
        body: dict[str, Any] = {"source_language": source,
                                "items": items if items is not None else [{"id": f"i{n}", "text": t} for n, t in enumerate(texts)]}
        if provider is not None:
            body["provider"] = provider
            body["model"] = model
        if glossary is not None:
            body["options"] = {"glossary": glossary}
        extra = kwargs.pop("extra_body", None)
        if extra:
            body.update(extra)
        return await self.post("/v1/translate", body, **kwargs)

    async def request_rows(self) -> list:
        """The request_log rows in the database, oldest first."""
        from sqlalchemy import select

        from translation_service.db.models import RequestLog
        async with self.pg.sessionmaker() as session:
            return list((await session.execute(select(RequestLog).order_by(RequestLog.created_at))).scalars().all())

    async def row(self, request_id: str):
        rows = [r for r in await self.request_rows() if r.request_id == request_id]
        assert len(rows) == 1, f"expected one request_log row for {request_id}, found {len(rows)}"
        return rows[0]

    # ---------------------------------------------------------------- glossary shortcuts
    async def create_entry(self, english: str, native: str, *, language: str = "kn", wrong: Sequence[str] = (), ok: Sequence[str] = (),
                           ready: bool = False, note: str | None = None, **kwargs: Any) -> dict[str, Any]:
        body: dict[str, Any] = {"english_term": english, "language": language, "native_term": native,
                                "wrong_english": list(wrong), "also_ok": list(ok)}
        if note is not None:
            body["note"] = note
        response = await self.post("/v1/glossary/entries", body, **kwargs)
        assert response.status_code == 201, response.text
        entry = response.json()
        if ready:
            entry = await self.set_status(entry["id"], "ready", **kwargs)
        return entry

    async def set_status(self, entry_id: str, status: str, **kwargs: Any) -> dict[str, Any]:
        response = await self.patch(f"/v1/glossary/entries/{entry_id}", {"status": status}, **kwargs)
        assert response.status_code == 200, response.text
        return response.json()

    # ---------------------------------------------------------------- limits
    def set_rate_clock(self, clock: Callable[[], float]) -> None:
        """Put a fake clock under both rate limiters: the per-service one (the app keeps it on app.state.rate_limiter, "tests may put their
        own there") and the shared window of the requests that do not look like a service token (inside the middleware)."""
        assert self.settings.RATE_LIMIT_PER_MINUTE > 0, "the rate limiter is off (RATE_LIMIT_PER_MINUTE is 0)"
        self.app.state.rate_limiter = FixedWindowRateLimiter(self.settings.RATE_LIMIT_PER_MINUTE, clock=clock)
        self.app.middleware_stack = self.app.build_middleware_stack()
        layer: Any = self.app.middleware_stack
        while layer is not None:
            if isinstance(layer, RequestLimitsMiddleware):
                layer._unauthenticated._clock = clock
                return
            layer = getattr(layer, "app", None)
        raise AssertionError("RequestLimitsMiddleware not found in the middleware stack")


_CHECKER: OpenApiChecker | None = None


def _shared_checker() -> OpenApiChecker:
    global _CHECKER
    if _CHECKER is None:
        _CHECKER = OpenApiChecker()
    return _CHECKER


class FakeClock:
    def __init__(self, start: float = 1000.0):
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


# ------------------------------------------------------------------------------------------------------------------------- logs
def parse_log_lines(output: str) -> list[dict[str, Any]]:
    return [json.loads(line) for line in output.splitlines() if line.startswith("{")]


def summaries(lines: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    return [line for line in lines if line.get("event") == "request"]


async def sleep_then(seconds: float, answer: httpx.Response) -> httpx.Response:
    await asyncio.sleep(seconds)
    return answer
