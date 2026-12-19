"""Glossary: entries, API, export in the Bhashini template format, and the applier that acts on outputs."""
from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from translation_service.config import Settings
from translation_service.glossary.apply import DbGlossaryApplier, GlossaryApplier, NoopGlossaryApplier

__all__ = ["DbGlossaryApplier", "GlossaryApplier", "NoopGlossaryApplier", "build_applier"]


def build_applier(settings: Settings, sessionmaker: async_sessionmaker[AsyncSession] | None) -> GlossaryApplier:
    """The database backed applier; without a database there is nothing to read, so the no-op one."""
    if sessionmaker is None:
        return NoopGlossaryApplier()
    return DbGlossaryApplier(sessionmaker, settings)
