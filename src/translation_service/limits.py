"""
Request size and rate limits.

Body size (MAX_REQUEST_BYTES): a request is refused with 413 when its Content-Length is too large, and also when the bytes that
actually arrive are too many, because a body without a Content-Length (chunked) or with a wrong one must not get past the limit.
It applies to every path and is checked before authentication.

Rate (RATE_LIMIT_PER_MINUTE, 0 means everything below is off): a fixed one-minute window, answered with 429 and Retry-After when used up.
- Per calling service, AFTER authentication: `get_auth_context` calls `enforce_rate_limit(request, service_id)` once the token and the
  tenant are accepted, so the key is a service id that exists, never a value chosen by the caller. One entry per service: memory is bounded
  by the number of calling services, and a flood of invented tokens cannot touch the window of a real caller (it never reaches this point).
- Before authentication, one coarse shared window for requests whose Authorization header is not `Bearer svc_<token>` (limit: 10 times
  RATE_LIMIT_PER_MINUTE). It slows down someone who brute-forces credentials without keying on anything the attacker picks.
  A request with a well-formed header is not counted here: it is counted per service once it authenticates.
- `/health` and `/ready` never authenticate and are exempt from the rate limit.
The counters live in the memory of THIS process: with several workers or containers each one counts on its own, so the effective limit
of a deployment is the setting times the number of processes. It is a guard against a runaway caller, not a billing meter.
"""
from __future__ import annotations

import math
import time
import uuid
from collections import OrderedDict
from collections.abc import Callable

from fastapi import HTTPException as FastAPIHTTPException
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

# the same prefix as auth.TOKEN_PREFIX (a test keeps them equal); auth imports this module, so it cannot be imported from there
SERVICE_TOKEN_PREFIX = "svc_"

EXEMPT_PATHS = frozenset({"/health", "/ready"})
RATE_WINDOW_SECONDS = 60.0
DEFAULT_MAX_KEYS = 10_000
UNAUTHENTICATED_KEY = "unauthenticated"
UNAUTHENTICATED_FACTOR = 10
BODY_TOO_LARGE_DETAIL = "Request body too large."
RATE_LIMITED_DETAIL = "Rate limit exceeded."


class BodyTooLarge(HTTPException):
    """Raised while the body is read. It is an HTTPException so that FastAPI's body parsing lets it through and answers 413."""

    def __init__(self) -> None:
        super().__init__(status_code=413, detail=BODY_TOO_LARGE_DETAIL)


class RateLimited(FastAPIHTTPException):
    """429 with Retry-After: the answer of a window that is used up."""

    def __init__(self, retry_after: int) -> None:
        super().__init__(status_code=429, detail=RATE_LIMITED_DETAIL, headers={"Retry-After": str(retry_after)})


def is_service_token_header(authorization: str | None) -> bool:
    """Whether the header is shaped like `Bearer svc_<token>` (scheme in any letter case, one space, one token). Shape only: not checked."""
    if authorization is None:
        return False
    parts = authorization.split(" ")
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return False
    token = parts[1]
    return token.startswith(SERVICE_TOKEN_PREFIX) and len(token) > len(SERVICE_TOKEN_PREFIX) and token.strip() == token


class FixedWindowRateLimiter:
    """At most `limit` hits per key per window; limit 0 switches it off. A key is a service id (or one fixed name), so the table is small;
    `max_keys` is only a safety net: past it, expired windows go first and then the oldest."""

    def __init__(self, limit: int, *, window_seconds: float = RATE_WINDOW_SECONDS, clock: Callable[[], float] = time.monotonic,
                 max_keys: int = DEFAULT_MAX_KEYS) -> None:
        if limit < 0:
            raise ValueError("limit must be 0 (off) or more")
        if max_keys < 1:
            raise ValueError("max_keys must be at least 1")
        self.limit = limit
        self.window_seconds = window_seconds
        self.max_keys = max_keys
        self._clock = clock
        # key -> [window start, hits in the window]; ordered by window start, oldest first
        self._windows: OrderedDict[str, list[float]] = OrderedDict()

    @property
    def tracked(self) -> int:
        return len(self._windows)

    def hit(self, key: str) -> None:
        """Count one call; raise RateLimited when the window of `key` is used up. Never awaits, so it needs no lock."""
        if self.limit == 0:
            return
        now = self._clock()
        window = self._windows.get(key)
        if window is not None and now - window[0] < self.window_seconds:
            if window[1] >= self.limit:
                raise RateLimited(max(1, math.ceil(window[0] + self.window_seconds - now)))
            window[1] += 1
            return
        self._windows.pop(key, None)
        self._windows[key] = [now, 1]
        self._trim(now)

    def _trim(self, now: float) -> None:
        while len(self._windows) > 0:
            oldest = next(iter(self._windows.values()))
            if now - oldest[0] < self.window_seconds and len(self._windows) <= self.max_keys:
                return
            self._windows.popitem(last=False)


def get_rate_limiter(request: Request) -> FixedWindowRateLimiter:
    """The per-service limiter of the app, created on first use from RATE_LIMIT_PER_MINUTE (tests may put their own on `app.state`).
    An app that has no settings at all (a bare test app that only uses the authentication) has no limit."""
    state = request.app.state
    limiter = getattr(state, "rate_limiter", None)
    if limiter is None:
        settings = getattr(state, "settings", None)
        limiter = FixedWindowRateLimiter(0 if settings is None else settings.RATE_LIMIT_PER_MINUTE)
        state.rate_limiter = limiter
    return limiter


def enforce_rate_limit(request: Request, service_id: uuid.UUID) -> None:
    """Called by the authentication once a calling service is accepted. Raises RateLimited (429) when its minute is used up."""
    get_rate_limiter(request).hit(str(service_id))


class RequestLimitsMiddleware:
    def __init__(self, app: ASGIApp, *, max_bytes: int, rate_limit_per_minute: int,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.app = app
        self.max_bytes = max_bytes
        self.rate_limit_per_minute = rate_limit_per_minute
        # one shared window for requests that do not even look like a service token (0 stays off)
        self._unauthenticated = FixedWindowRateLimiter(rate_limit_per_minute * UNAUTHENTICATED_FACTOR, clock=clock, max_keys=1)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        request = Request(scope)

        if scope["path"] not in EXEMPT_PATHS and not is_service_token_header(request.headers.get("authorization")):
            try:
                self._unauthenticated.hit(UNAUTHENTICATED_KEY)
            except RateLimited as limited:
                await JSONResponse({"detail": RATE_LIMITED_DETAIL}, status_code=429, headers=limited.headers)(scope, receive, send)
                return

        declared = _declared_length(request.headers.get("content-length"))
        if declared is not None and declared > self.max_bytes:
            await JSONResponse({"detail": BODY_TOO_LARGE_DETAIL}, status_code=413)(scope, receive, send)
            return

        received = 0
        response_started = False

        async def counting_receive() -> Message:
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > self.max_bytes:
                    raise BodyTooLarge()
            return message

        async def tracking_send(message: Message) -> None:
            nonlocal response_started
            if message["type"] == "http.response.start":
                response_started = True
            await send(message)

        try:
            await self.app(scope, counting_receive, tracking_send)
        except BodyTooLarge:
            if response_started:
                raise
            await JSONResponse({"detail": BODY_TOO_LARGE_DETAIL}, status_code=413)(scope, receive, send)


def _declared_length(value: str | None) -> int | None:
    """The Content-Length as a number, or None when it is absent or not a number (the bytes are counted as they arrive anyway)."""
    if value is None:
        return None
    try:
        return int(value)
    except ValueError:
        return None
