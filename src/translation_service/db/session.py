"""
Engine and session helpers (written with the scaffold; the auth and database module may extend it).

Contract used by the rest of the service:
- `create_engine(settings) -> AsyncEngine` (asyncpg, pool sizes from DATABASE_POOL_MIN_SIZE / DATABASE_POOL_MAX_SIZE);
- `create_sessionmaker(engine) -> async_sessionmaker[AsyncSession]`, stored on `app.state.sessionmaker`;
- `get_session(request) -> AsyncIterator[AsyncSession]`, a FastAPI dependency that yields a session from `request.app.state.sessionmaker`.
"""
from __future__ import annotations

from collections.abc import AsyncIterator

from fastapi import Request
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from translation_service.config import Settings


def create_engine(settings: Settings) -> AsyncEngine:
    """An async engine. Creating it does not connect: the first query does."""
    return create_async_engine(
        settings.DATABASE_URL,
        pool_size=settings.DATABASE_POOL_MIN_SIZE,
        max_overflow=settings.DATABASE_POOL_MAX_SIZE - settings.DATABASE_POOL_MIN_SIZE,
        pool_pre_ping=True,
    )


def create_sessionmaker(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(engine, expire_on_commit=False)


async def get_session(request: Request) -> AsyncIterator[AsyncSession]:
    sessionmaker = request.app.state.sessionmaker
    async with sessionmaker() as session:
        yield session
