"""
Create and manage tenants and calling services (plan section 4.1). There is no API for this on purpose: tokens are issued by someone
with access to the database.

    export DATABASE_URL=postgresql+asyncpg://user:pass@host:5432/translation
    python scripts/add_service.py create-tenant --id mitra --name "Mitra"
    python scripts/add_service.py create-service --name analytics-service --tenant mitra --tenant katha
    python scripts/add_service.py grant --service analytics-service --tenant dots
    python scripts/add_service.py revoke --service analytics-service --tenant dots
    python scripts/add_service.py rotate-token --service analytics-service
    python scripts/add_service.py deactivate-service --name analytics-service
    python scripts/add_service.py activate-service --name analytics-service
    python scripts/add_service.py deactivate-tenant --id mitra
    python scripts/add_service.py activate-tenant --id mitra
    python scripts/add_service.py list

A token is printed once, when it is created or rotated; only its SHA-256 hash is stored. `list` never shows tokens or hashes.
The logic is in the functions below (each takes an open session and commits its own change); `main` only parses arguments and prints.
"""
from __future__ import annotations

import argparse
import asyncio
import re
import sys
import uuid
from collections.abc import Sequence
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from translation_service.auth import generate_token, hash_token
from translation_service.db.models import CallingService, CallingServiceTenant, Tenant
from translation_service.dbsettings import DatabaseUrlError, load_database_url

TENANT_ID_PATTERN = re.compile(r"[a-z0-9_-]{1,50}")
MAX_NAME_CHARS = 100
JOINERS = ("\u200c", "\u200d")     # zero width non-joiner and joiner: needed to spell Indic words
TOKEN_WARNING = "This token is shown only once and cannot be shown again. Store it now; only its hash is kept."


class ScriptError(Exception):
    """A problem the operator can fix (bad input, unknown or duplicate name). The message is safe to print."""


@dataclass(frozen=True)
class TenantView:
    id: str
    name: str
    is_active: bool


@dataclass(frozen=True)
class ServiceView:
    id: uuid.UUID
    name: str
    is_active: bool
    tenants: tuple[TenantView, ...]


# ------------------------------------------------------------------ validation
def clean_tenant_id(value: str) -> str:
    """A tenant id is a lower-case slug (a-z, 0-9, '_' and '-', 1 to 50 characters); it is exactly what clients send in X-Tenant-Id."""
    if TENANT_ID_PATTERN.fullmatch(value) is None:
        raise ScriptError(f"invalid tenant id {value!r}: use 1 to 50 characters from a-z, 0-9, '_' and '-' (lower case)")
    return value


def clean_name(value: str, what: str) -> str:
    """A display name: surrounding blanks removed, 1 to 100 printable characters (the two joiners that Indic spelling needs are allowed)."""
    name = value.strip()
    if len(name) == 0:
        raise ScriptError(f"the {what} name must not be blank")
    if len(name) > MAX_NAME_CHARS:
        raise ScriptError(f"the {what} name must be at most {MAX_NAME_CHARS} characters, got {len(name)}")
    visible = name
    for joiner in JOINERS:
        visible = visible.replace(joiner, "")
    if len(visible) == 0:
        raise ScriptError(f"the {what} name must not be blank")
    if not visible.isprintable():
        raise ScriptError(f"the {what} name must not contain control characters")
    return name


# ------------------------------------------------------------------ lookups
async def _tenant(session: AsyncSession, tenant_id: str) -> Tenant:
    tenant = await session.get(Tenant, clean_tenant_id(tenant_id))
    if tenant is None:
        raise ScriptError(f"unknown tenant {tenant_id!r}")
    return tenant


async def _active_tenant(session: AsyncSession, tenant_id: str) -> Tenant:
    tenant = await _tenant(session, tenant_id)
    if tenant.is_active is not True:
        raise ScriptError(f"tenant {tenant_id!r} is inactive")
    return tenant


async def _service(session: AsyncSession, name: str) -> CallingService:
    service = (await session.execute(select(CallingService).where(CallingService.name == clean_name(name, "service")))).scalar_one_or_none()
    if service is None:
        raise ScriptError(f"unknown service {name!r}")
    return service


async def _is_granted(session: AsyncSession, service_id: uuid.UUID, tenant_id: str) -> bool:
    return await session.get(CallingServiceTenant, (service_id, tenant_id)) is not None


async def _commit(session: AsyncSession, conflict_message: str) -> None:
    """Commit; a unique violation from a concurrent run of the script becomes the same error as a duplicate found by the checks."""
    try:
        await session.commit()
    except IntegrityError as error:
        await session.rollback()
        raise ScriptError(conflict_message) from error


# ------------------------------------------------------------------ commands
async def create_tenant(session: AsyncSession, tenant_id: str, name: str) -> None:
    tenant_id = clean_tenant_id(tenant_id)
    name = clean_name(name, "tenant")
    if await session.get(Tenant, tenant_id) is not None:
        raise ScriptError(f"tenant {tenant_id!r} already exists")
    session.add(Tenant(id=tenant_id, name=name))
    await _commit(session, f"tenant {tenant_id!r} already exists")


async def create_service(session: AsyncSession, name: str, tenant_ids: Sequence[str]) -> tuple[uuid.UUID, str]:
    """Create the service and grant its tenants in one transaction. Returns (service id, the new token): the only time the token exists."""
    name = clean_name(name, "service")
    if len(tenant_ids) == 0:
        raise ScriptError("a service needs at least one --tenant")
    wanted = list(dict.fromkeys(clean_tenant_id(tenant_id) for tenant_id in tenant_ids))
    for tenant_id in wanted:
        await _active_tenant(session, tenant_id)
    exists = (await session.execute(select(CallingService.id).where(CallingService.name == name))).scalar_one_or_none()
    if exists is not None:
        raise ScriptError(f"service {name!r} already exists")
    token = generate_token()
    service = CallingService(id=uuid.uuid4(), name=name, bearer_token_hash=hash_token(token))
    session.add(service)
    session.add_all(CallingServiceTenant(service_id=service.id, tenant_id=tenant_id) for tenant_id in wanted)
    await _commit(session, f"service {name!r} already exists")
    return service.id, token


async def grant(session: AsyncSession, service_name: str, tenant_id: str) -> None:
    service = await _service(session, service_name)
    tenant = await _active_tenant(session, tenant_id)
    if await _is_granted(session, service.id, tenant.id):
        raise ScriptError(f"tenant {tenant.id!r} is already granted to service {service.name!r}")
    session.add(CallingServiceTenant(service_id=service.id, tenant_id=tenant.id))
    await _commit(session, f"tenant {tenant.id!r} is already granted to service {service.name!r}")


async def revoke(session: AsyncSession, service_name: str, tenant_id: str) -> None:
    service = await _service(session, service_name)
    tenant = await _tenant(session, tenant_id)
    link = await session.get(CallingServiceTenant, (service.id, tenant.id))
    if link is None:
        raise ScriptError(f"tenant {tenant.id!r} is not granted to service {service.name!r}")
    await session.delete(link)
    await session.commit()


async def rotate_token(session: AsyncSession, service_name: str) -> str:
    """Replace the token of a service. The old hash is overwritten, so the old token stops working with the commit."""
    service = await _service(session, service_name)
    if service.is_active is not True:
        raise ScriptError(f"service {service.name!r} is inactive: a new token would not work")
    token = generate_token()
    service.bearer_token_hash = hash_token(token)
    await session.commit()
    return token


async def deactivate_service(session: AsyncSession, name: str) -> None:
    service = await _service(session, name)
    if service.is_active is not True:
        raise ScriptError(f"service {service.name!r} is already inactive")
    service.is_active = False
    await session.commit()


async def deactivate_tenant(session: AsyncSession, tenant_id: str) -> None:
    tenant = await _tenant(session, tenant_id)
    if tenant.is_active is not True:
        raise ScriptError(f"tenant {tenant.id!r} is already inactive")
    tenant.is_active = False
    await session.commit()


async def activate_service(session: AsyncSession, name: str) -> None:
    """The reverse of deactivate_service: the same token works again (a deactivation keeps the hash and the grants)."""
    service = await _service(session, name)
    if service.is_active is True:
        raise ScriptError(f"service {service.name!r} is already active")
    service.is_active = True
    await session.commit()


async def activate_tenant(session: AsyncSession, tenant_id: str) -> None:
    tenant = await _tenant(session, tenant_id)
    if tenant.is_active is True:
        raise ScriptError(f"tenant {tenant.id!r} is already active")
    tenant.is_active = True
    await session.commit()


async def list_all(session: AsyncSession) -> tuple[list[ServiceView], list[TenantView]]:
    """Every service with its granted tenants, and every tenant. Tokens and hashes are never selected."""
    tenants = {
        row.id: TenantView(id=row.id, name=row.name, is_active=row.is_active)
        for row in (await session.execute(select(Tenant.id, Tenant.name, Tenant.is_active).order_by(Tenant.id))).all()}
    grants: dict[uuid.UUID, list[TenantView]] = {}
    for service_id, tenant_id in (await session.execute(
            select(CallingServiceTenant.service_id, CallingServiceTenant.tenant_id).order_by(CallingServiceTenant.tenant_id))).all():
        grants.setdefault(service_id, []).append(tenants[tenant_id])
    services = [
        ServiceView(id=row.id, name=row.name, is_active=row.is_active, tenants=tuple(grants.get(row.id, ())))
        for row in (await session.execute(
            select(CallingService.id, CallingService.name, CallingService.is_active).order_by(CallingService.name))).all()]
    return services, list(tenants.values())


def format_listing(services: Sequence[ServiceView], tenants: Sequence[TenantView]) -> list[str]:
    def flag(active: bool) -> str:
        return "active" if active else "inactive"

    lines = ["services:"] if len(services) > 0 else ["services: none"]
    for service in services:
        lines.append(f"  {service.name} [{flag(service.is_active)}] id={service.id}")
        if len(service.tenants) == 0:
            lines.append("    (no tenants granted)")
        for tenant in service.tenants:
            lines.append(f"    tenant {tenant.id} [{flag(tenant.is_active)}]")
    lines.append("tenants:" if len(tenants) > 0 else "tenants: none")
    for tenant in tenants:
        lines.append(f"  {tenant.id} [{flag(tenant.is_active)}] {tenant.name}")
    return lines


# ------------------------------------------------------------------ command line
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Manage tenants and calling services of the translation service (reads DATABASE_URL).")
    commands = parser.add_subparsers(dest="command", required=True)

    command = commands.add_parser("create-tenant", help="create a tenant")
    command.add_argument("--id", required=True, help="lower-case slug, for example mitra")
    command.add_argument("--name", required=True)

    command = commands.add_parser("create-service", help="create a calling service, grant tenants, print its token once")
    command.add_argument("--name", required=True)
    command.add_argument("--tenant", action="append", default=[], help="tenant id to grant; repeat for several")

    command = commands.add_parser("grant", help="let a service act for a tenant")
    command.add_argument("--service", required=True)
    command.add_argument("--tenant", required=True)

    command = commands.add_parser("revoke", help="stop a service acting for a tenant")
    command.add_argument("--service", required=True)
    command.add_argument("--tenant", required=True)

    command = commands.add_parser("rotate-token", help="issue a new token; the old one stops working at once")
    command.add_argument("--service", required=True)

    command = commands.add_parser("deactivate-service", help="switch a service off (its token stops working)")
    command.add_argument("--name", required=True)

    command = commands.add_parser("activate-service", help="switch a deactivated service on again (its old token works again)")
    command.add_argument("--name", required=True)

    command = commands.add_parser("deactivate-tenant", help="switch a tenant off for every service")
    command.add_argument("--id", required=True)

    command = commands.add_parser("activate-tenant", help="switch a deactivated tenant on again")
    command.add_argument("--id", required=True)

    commands.add_parser("list", help="show services with their tenants (never tokens or hashes)")
    return parser


def token_lines(token: str) -> list[str]:
    return [f"token: {token}", f"WARNING: {TOKEN_WARNING}"]


async def execute(args: argparse.Namespace, session: AsyncSession) -> list[str]:
    """Run the parsed command; returns the lines to print."""
    command: str = args.command
    if command == "create-tenant":
        await create_tenant(session, args.id, args.name)
        return [f"created tenant {args.id}"]
    if command == "create-service":
        service_id, token = await create_service(session, args.name, args.tenant)
        granted = ", ".join(dict.fromkeys(args.tenant))
        return [f"created service {args.name.strip()} (id {service_id}) for tenants: {granted}", *token_lines(token)]
    if command == "grant":
        await grant(session, args.service, args.tenant)
        return [f"granted tenant {args.tenant} to service {args.service}"]
    if command == "revoke":
        await revoke(session, args.service, args.tenant)
        return [f"revoked tenant {args.tenant} from service {args.service}"]
    if command == "rotate-token":
        token = await rotate_token(session, args.service)
        return [f"rotated the token of service {args.service}; the old token no longer works", *token_lines(token)]
    if command == "deactivate-service":
        await deactivate_service(session, args.name)
        return [f"deactivated service {args.name}"]
    if command == "deactivate-tenant":
        await deactivate_tenant(session, args.id)
        return [f"deactivated tenant {args.id}"]
    if command == "activate-service":
        await activate_service(session, args.name)
        return [f"activated service {args.name}"]
    if command == "activate-tenant":
        await activate_tenant(session, args.id)
        return [f"activated tenant {args.id}"]
    if command == "list":
        services, tenants = await list_all(session)
        return format_listing(services, tenants)
    raise ScriptError(f"unknown command {command!r}")


async def run(args: argparse.Namespace, database_url: str) -> list[str]:
    engine = create_async_engine(database_url)
    try:
        async with async_sessionmaker(engine, expire_on_commit=False)() as session:
            return await execute(args, session)
    finally:
        await engine.dispose()


def write_line(stream, line: str) -> None:
    stream.write(line + "\n")


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        database_url = load_database_url()
    except DatabaseUrlError as error:
        write_line(sys.stderr, f"error: {error}")
        return 2
    try:
        lines = asyncio.run(run(args, database_url))
    except ScriptError as error:
        write_line(sys.stderr, f"error: {error}")
        return 1
    except (OSError, SQLAlchemyError) as error:
        # The text of a driver error can contain the connection URL, so only its type is shown.
        write_line(sys.stderr, f"error: the database could not be reached or refused the change ({type(error).__name__})")
        return 1
    for line in lines:
        write_line(sys.stdout, line)
    return 0


if __name__ == "__main__":
    sys.exit(main())
