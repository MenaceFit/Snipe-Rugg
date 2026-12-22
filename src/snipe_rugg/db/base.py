"""Async SQLAlchemy engine/session setup.

Schema uses portable column types (String, Numeric, DateTime, Boolean, JSON) so
everything runs on sqlite+aiosqlite (the default) or postgres+asyncpg.
init_models() creates missing tables and upgrades the few whose shape changed
between releases (db/upgrade.py), so an existing database keeps its rows.
"""
from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from sqlalchemy import event
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import DeclarativeBase

DEFAULT_SQLITE_URL = "sqlite+aiosqlite:///snipe_rugg.db"
"""A file in the current folder: nothing to install or configure."""


class Base(DeclarativeBase):
    pass


class DatabaseUnusable(Exception):
    """Its message never repeats the address, which may hold a password."""


_DRIVERS = {"postgres": "postgresql+asyncpg", "postgresql": "postgresql+asyncpg", "sqlite": "sqlite+aiosqlite"}


def create_engine(database_url: str = "", *, echo: bool = False, **kwargs: object) -> AsyncEngine:
    kind, separator, rest = (database_url or DEFAULT_SQLITE_URL).partition("://")
    url = f"{_DRIVERS.get(kind, kind)}{separator}{rest}"
    engine = create_async_engine(url, echo=echo, **kwargs)  # type: ignore[arg-type]
    if engine.dialect.name == "sqlite":
        event.listen(engine.sync_engine, "connect", _share_the_file)
    return engine


@asynccontextmanager
async def open_database(url: str = "") -> AsyncIterator[AsyncEngine]:
    """With its tables ready. Without address: a file in the current folder."""
    engine = None
    try:
        engine = create_engine(url)
        await init_models(engine)
    except (OSError, ImportError, SQLAlchemyError) as exc:
        if engine is not None:
            await engine.dispose()
        raise DatabaseUnusable(
            f"The database given by DATABASE_URL can't be used ({type(exc).__name__}). Leave DATABASE_URL empty "
            "in the .env file to keep everything in a file of this folder instead."
        ) from exc
    try:
        yield engine
    finally:
        await engine.dispose()


def _share_the_file(connection: Any, _record: object) -> None:
    """Several tasks, or a second terminal, use the same database: readers and a
    writer must not lock each other out, and two writers wait their turn."""
    cursor = connection.cursor()
    cursor.execute("PRAGMA journal_mode=WAL")
    cursor.execute("PRAGMA synchronous=NORMAL")
    cursor.execute("PRAGMA busy_timeout=30000")
    cursor.close()


def create_session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(engine, expire_on_commit=False)


async def init_models(engine: AsyncEngine) -> None:
    import snipe_rugg.db.models
    import snipe_rugg.db.radar_models  # noqa: F401  (both register their tables on Base)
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
