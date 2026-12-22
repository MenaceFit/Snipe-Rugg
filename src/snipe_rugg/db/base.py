"""Async SQLAlchemy engine/session setup.

Schema uses portable column types (String, Numeric, DateTime, Boolean, JSON) so
everything runs on sqlite+aiosqlite (the default) or postgres+asyncpg.
init_models() creates missing tables and upgrades the few whose shape changed
between releases (db/upgrade.py), so an existing database keeps its rows.
"""
from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import aiosqlite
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

_PATIENCE_SECONDS = 30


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
        event.listen(engine.sync_engine, "connect", lambda connection, _record: connection.run_async(_share_the_file))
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
        raise DatabaseUnusable(_what_to_do(url, exc)) from exc
    try:
        yield engine
    finally:
        await engine.dispose()


def _what_to_do(url: str, problem: Exception) -> str:
    if url:
        return (
            f"The database given by DATABASE_URL can't be used ({type(problem).__name__}). Leave DATABASE_URL empty "
            "in the .env file to keep everything in a file of this folder instead."
        )
    return (
        f"The file {Path.cwd() / 'snipe_rugg.db'} can't be used ({getattr(problem, 'orig', None) or problem}). "
        "Start the program from a folder it can write in."
    )


async def _share_the_file(connection: aiosqlite.Connection) -> None:
    """Several tasks, or a second terminal, use the same database: readers and a
    writer must not lock each other out, and two writers wait their turn."""
    await connection.execute(f"PRAGMA busy_timeout={_PATIENCE_SECONDS * 1000}")
    deadline = time.monotonic() + _PATIENCE_SECONDS
    while True:
        try:
            await connection.execute("PRAGMA journal_mode=WAL")
            break
        except aiosqlite.OperationalError as exc:
            # On a new file, SQLite doesn't wait for whoever is making the same change.
            if "locked" not in str(exc) or time.monotonic() > deadline:
                raise
            await asyncio.sleep(0.05)
    await connection.execute("PRAGMA synchronous=NORMAL")


def create_session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(engine, expire_on_commit=False)


_ONE_AT_A_TIME = {"sqlite": "BEGIN IMMEDIATE", "postgresql": "SELECT pg_advisory_xact_lock(730684)"}


async def init_models(engine: AsyncEngine) -> None:
    import snipe_rugg.db.models
    import snipe_rugg.db.radar_models  # noqa: F401  (both register their tables on Base)
    from snipe_rugg.db.upgrade import upgrade_schema

    async with engine.begin() as conn:
        # Two programs started together would both find a table missing and create it.
        await conn.exec_driver_sql(_ONE_AT_A_TIME[engine.dialect.name])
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
