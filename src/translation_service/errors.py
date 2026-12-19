"""
Error vocabulary of the service.

Item level problems are returned inside a 200 response with one of the ERROR_* kinds (they are the same kinds the analytics-service
translation step already uses). Whole-request problems are HTTP errors raised with the helpers below; the wording of the auth
errors is the wording of AI-Service so that clients treat both services the same way.
"""
from __future__ import annotations

from fastapi import HTTPException

ERROR_AUTH = "auth"                  # the provider rejected our credentials
ERROR_BAD_REQUEST = "bad_request"    # this text is not accepted (too long, unsupported pair): retrying it is futile
ERROR_SERVICE = "service"            # the provider failed after its retries (5xx, timeout, network, malformed answer)
ERROR_QUOTA = "quota"                # the provider's rate limit or quota
ERROR_KINDS = (ERROR_AUTH, ERROR_BAD_REQUEST, ERROR_SERVICE, ERROR_QUOTA)
MAX_TENANT_ID_CHARS = 50      # the longest tenant id the add_service script accepts


class ProviderError(Exception):
    """A provider could not do a call. The message is safe to log and to return: it never holds request text, a token or a response body."""

    def __init__(self, message: str, kind: str = ERROR_SERVICE):
        if kind not in ERROR_KINDS:
            raise ValueError(f"unknown error kind {kind!r}")
        super().__init__(message)
        self.kind = kind
        self.message = message


# ---- HTTP errors (detail strings of the auth ones are AI-Service's)
def missing_authorization() -> HTTPException:
    return HTTPException(status_code=401, detail="Missing or malformed Authorization header.")


def invalid_token() -> HTTPException:
    return HTTPException(status_code=401, detail="Invalid bearer token.")


def missing_tenant_header() -> HTTPException:
    return HTTPException(status_code=400, detail="Missing X-Tenant-Id header.")


def tenant_not_authorised(tenant_id: str) -> HTTPException:
    # never echo a huge header back
    shown = tenant_id if len(tenant_id) <= MAX_TENANT_ID_CHARS else tenant_id[:MAX_TENANT_ID_CHARS] + "..."
    return HTTPException(status_code=403, detail=f"Service is not authorised to act on behalf of tenant '{shown}'.")


def unprocessable(detail: str) -> HTTPException:
    return HTTPException(status_code=422, detail=detail)


def provider_unavailable(detail: str) -> HTTPException:
    """Every provider call of the request failed (outage, rejected credentials)."""
    return HTTPException(status_code=502, detail=detail)


def no_provider_available(detail: str) -> HTTPException:
    return HTTPException(status_code=503, detail=detail)
