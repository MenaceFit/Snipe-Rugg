"""Async SQLAlchemy engine/session setup.

Schema uses portable column types (String, Numeric, DateTime, Boolean, JSON) so
everything runs on sqlite+aiosqlite (the default) or postgres+asyncpg.
init_models() creates missing tables and upgrades the few whose shape changed
between releases (db/upgrade.py), so an existing database keeps its rows.
"""
from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import DeclarativeBase


class Base(DeclarativeBase):
    pass


def create_engine(database_url: str, *, echo: bool = False, **kwargs: object) -> AsyncEngine:
    return create_async_engine(database_url, echo=echo, **kwargs)  # type: ignore[arg-type]


def create_session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(engine, expire_on_commit=False)


async def init_models(engine: AsyncEngine) -> None:
    import snipe_rugg.db.models  # noqa: F401  (registers the tables on Base)
    from snipe_rugg.db.upgrade import upgrade_schema

    async with engine.begin() as conn:
        await conn.run_sync(upgrade_schema)
        await conn.run_sync(Base.metadata.create_all)


@asynccontextmanager
async def session_scope(session_factory: async_sessionmaker[AsyncSession]) -> AsyncIterator[AsyncSession]:
    async with session_factory() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise
