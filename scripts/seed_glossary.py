"""
Add the first glossary entry of a tenant: the Kannada word for farming, which Bhashini Indic-trans-v4 translates as "business" (plan 6.3).

    DATABASE_URL=postgresql+asyncpg://... python scripts/seed_glossary.py --tenant mitra

Running it again is a no-op that says so. The tenant must exist already.
"""
from __future__ import annotations

import argparse
import asyncio
import sys
from collections.abc import Sequence

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from translation_service.db.models import Tenant
from translation_service.dbsettings import DatabaseUrlError, load_database_url
from translation_service.glossary.service import DuplicateEntry, GlossaryService

ENTRY = dict(
    english_term="farming",
    language="kn",
    native_term="ವ್ಯವಸಾಯ",
    also_ok=["agriculture", "cultivation"],
    wrong_english=["business"],
    note="Bhashini Indic-trans-v4 returns business",
    status="ready",
)
DEFAULT_MAX_TERM_CHARS = 100


class SeedError(Exception):
    """A problem the person running the script can fix; the message says what."""


async def seed(sessionmaker: async_sessionmaker[AsyncSession], tenant_id: str) -> str:
    """Add the entry; returns the line to print (what was done, or that nothing was)."""
    async with sessionmaker() as session:
        tenant = (await session.execute(select(Tenant.id).where(Tenant.id == tenant_id))).scalar_one_or_none()
        if tenant is None:
            raise SeedError(f"tenant '{tenant_id}' does not exist: create it first")
        service = GlossaryService(session, tenant_id, max_term_chars=DEFAULT_MAX_TERM_CHARS, export_max_rows=1)
        try:
            entry = await service.create(**ENTRY)
        except DuplicateEntry as duplicate:
            return f"nothing to do: the entry already exists for tenant '{tenant_id}' (id {duplicate.existing_id})"
        return f"added entry {entry.id} for tenant '{tenant_id}' (status ready)"


async def run(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Add the first glossary entry (farming, kn) to a tenant.")
    parser.add_argument("--tenant", required=True, help="id of an existing tenant, for example mitra")
    args = parser.parse_args(argv)
    try:
        database_url = load_database_url()
    except DatabaseUrlError as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    engine = create_async_engine(database_url)
    try:
        print(await seed(async_sessionmaker(engine, expire_on_commit=False), args.tenant))
    except SeedError as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    finally:
        await engine.dispose()
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(run()))
