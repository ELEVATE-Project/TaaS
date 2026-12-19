"""
Tenant authentication, the way AI-Service does it (its docs/auth-and-tenants.md).

`Authorization: Bearer svc_<token>` names the calling service (the SHA-256 hash of the token is looked up in `calling_services`);
`X-Tenant-Id` names the tenant it acts for (must be granted in `calling_service_tenants`, and the tenant must be active).
Error statuses and detail strings are in translation_service.errors.

Every route that needs a tenant declares `auth: AuthContext = Depends(get_auth_context)`. Tests of other modules replace the dependency with
`app.dependency_overrides[get_auth_context]`.

Order of the checks (a caller learns nothing about a later check from an earlier failure):
1. the Authorization header is a well formed bearer header           -> 401 Missing or malformed Authorization header.
2. the token belongs to an active calling service                    -> 401 Invalid bearer token.
3. the X-Tenant-Id header is present and not blank                   -> 400 Missing X-Tenant-Id header.
4. the tenant exists, is active and is granted to the service        -> 403 Service is not authorised ...
An unknown token and an inactive service give the same 401, and an unknown tenant, an inactive tenant and a tenant that is not granted
give the same 403, so neither tokens nor tenant ids can be probed. Neither a token nor its hash is ever logged or returned.
"""
from __future__ import annotations

import hashlib
import hmac
import secrets
import uuid
from dataclasses import dataclass
from typing import Annotated

import structlog
from fastapi import Depends, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from translation_service.db.models import CallingService, CallingServiceTenant, Tenant
from translation_service.db.session import get_session
from translation_service.errors import invalid_token, missing_authorization, missing_tenant_header, tenant_not_authorised
from translation_service.limits import enforce_rate_limit

TOKEN_PREFIX = "svc_"
TOKEN_RANDOM_BYTES = 32          # token_urlsafe(32) is 43 url-safe characters, 256 bits of randomness
BEARER_SCHEME = "bearer"
TENANT_HEADER = "X-Tenant-Id"


@dataclass(frozen=True)
class AuthContext:
    service_id: uuid.UUID
    service_name: str
    tenant_id: str


def generate_token() -> str:
    """A new calling-service token: 'svc_' plus 43 url-safe characters from the operating system's random source."""
    return TOKEN_PREFIX + secrets.token_urlsafe(TOKEN_RANDOM_BYTES)


def hash_token(token: str) -> str:
    """The SHA-256 hex digest that is stored instead of the token (the token is high entropy, so a plain hash is enough)."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def parse_bearer_token(header: str | None) -> str:
    """The token of an 'Authorization: Bearer <token>' header. Strictly one space and one token; the scheme is case-insensitive."""
    if header is None:
        raise missing_authorization()
    parts = header.split(" ")
    if len(parts) != 2:
        raise missing_authorization()
    scheme, token = parts
    if scheme.lower() != BEARER_SCHEME or len(token) == 0 or len(token.strip()) != len(token):
        raise missing_authorization()
    return token


def read_tenant_header(request: Request) -> str:
    value = request.headers.get(TENANT_HEADER)
    if value is None or len(value.strip()) == 0:
        raise missing_tenant_header()
    return value.strip()


async def find_active_service(session: AsyncSession, token: str) -> CallingService:
    """The active calling service that owns this token; one error for an unknown token, a wrong-shaped token and an inactive service."""
    if not token.startswith(TOKEN_PREFIX):
        raise invalid_token()
    token_hash = hash_token(token)
    service = (await session.execute(
        select(CallingService).where(CallingService.bearer_token_hash == token_hash))).scalar_one_or_none()
    # The database matched on the hash; the final decision on it is made in constant time, as the plan requires.
    if service is None or not hmac.compare_digest(service.bearer_token_hash, token_hash) or service.is_active is not True:
        raise invalid_token()
    return service


async def tenant_is_granted(session: AsyncSession, service_id: uuid.UUID, tenant_id: str) -> bool:
    """True when the tenant exists, is active and is granted to the service."""
    granted = (await session.execute(
        select(Tenant.id)
        .join(CallingServiceTenant, CallingServiceTenant.tenant_id == Tenant.id)
        .where(CallingServiceTenant.service_id == service_id, Tenant.id == tenant_id, Tenant.is_active.is_(True))
    )).scalar_one_or_none()
    return granted is not None


def record_caller(request: Request, context: AuthContext) -> None:
    """Tell the request summary (created by the tracing middleware) who called, so the request log and the logs name them."""
    summary = getattr(request.state, "summary", None)
    if summary is not None:
        summary.tenant_id = context.tenant_id
        summary.service_id = str(context.service_id)
    # auth runs in the task of the tracing middleware, so every later log line of the request names the caller
    structlog.contextvars.bind_contextvars(tenant_id=context.tenant_id, service_id=str(context.service_id))


async def get_auth_context(request: Request, session: Annotated[AsyncSession, Depends(get_session)]) -> AuthContext:
    """The authenticated caller of this request. The session is only used for the two lookups and released at once, so the request does
    not hold a database connection while it waits for a provider."""
    token = parse_bearer_token(request.headers.get("Authorization"))
    try:
        service = await find_active_service(session, token)
        tenant_id = read_tenant_header(request)
        if not await tenant_is_granted(session, service.id, tenant_id):
            raise tenant_not_authorised(tenant_id)
        context = AuthContext(service_id=service.id, service_name=service.name, tenant_id=tenant_id)
    finally:
        await session.rollback()
    record_caller(request, context)
    enforce_rate_limit(request, context.service_id)        # 429 once this service has used up its minute (limits.py)
    return context
