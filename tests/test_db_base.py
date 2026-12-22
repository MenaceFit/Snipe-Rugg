from __future__ import annotations

import asyncio
import os
from pathlib import Path

import pytest
from sqlalchemy import text

from snipe_rugg.db.base import DatabaseUnusable, create_engine, open_database


async def test_the_file_is_set_up_for_several_tasks_and_programs_at_once(tmp_path: Path) -> None:
    """A scan saves thousands of rows while the watch reads and a second terminal
    follows a wallet: readers must not block, and writers must wait their turn."""
    engine = create_engine(f"sqlite+aiosqlite:///{tmp_path}/shared.db")
    async with engine.connect() as connection:
        journal = (await connection.execute(text("PRAGMA journal_mode"))).scalar()
        patience = (await connection.execute(text("PRAGMA busy_timeout"))).scalar()
    await engine.dispose()
    assert (journal, patience) == ("wal", 30_000)


@pytest.mark.parametrize(
    ("given", "used"),
    [
        ("", "sqlite+aiosqlite:///snipe_rugg.db"),
        ("sqlite:///other.db", "sqlite+aiosqlite:///other.db"),
        ("postgres://me@db/radar", "postgresql+asyncpg://me@db/radar"),
        ("postgresql://me@db/radar", "postgresql+asyncpg://me@db/radar"),
        ("postgresql+asyncpg://me@db/radar", "postgresql+asyncpg://me@db/radar"),
    ],
)
def test_addresses_are_accepted_as_people_write_them(given: str, used: str) -> None:
    assert create_engine(given).url.render_as_string(hide_password=False) == used


@pytest.mark.parametrize("url", ["postgresql+asyncpg://me:s3cret@127.0.0.1:9/radar", "nonsense", "mysql://me:s3cret@db/radar"])
async def test_a_database_that_cannot_be_used_is_explained(url: str) -> None:
    with pytest.raises(DatabaseUnusable, match="DATABASE_URL") as caught:
        async with open_database(url):
            pass
    assert "s3cret" not in str(caught.value)


async def test_errors_of_the_work_itself_are_not_blamed_on_the_database(tmp_path: Path) -> None:
    with pytest.raises(OSError, match="disk on fire"):
        async with open_database(f"sqlite:///{tmp_path}/radar.db"):
            raise OSError("disk on fire")


@pytest.mark.parametrize("kind", ["sqlite", "postgresql"])
async def test_programs_started_together_on_a_new_database_all_work(kind: str, tmp_path: Path) -> None:
    """Seen live: `run` in one terminal, `hot` in another, and the second one gave up."""
    url = f"sqlite:///{tmp_path}/new.db"
    if kind == "postgresql":
        url = os.environ.get("TEST_DATABASE_URL", "")
        if not url:
            pytest.skip("TEST_DATABASE_URL not set")
        engine = create_engine(url)
        async with engine.begin() as connection:
            await connection.execute(text("DROP SCHEMA public CASCADE"))
            await connection.execute(text("CREATE SCHEMA public"))
        await engine.dispose()

    async def start() -> None:
        async with open_database(url) as engine, engine.connect() as connection:
            await connection.execute(text("SELECT count(*) FROM radar_wallets"))

    await asyncio.gather(*(start() for _ in range(8)))


async def test_a_file_that_cannot_be_used_is_not_blamed_on_a_setting_nobody_gave(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "snipe_rugg.db").mkdir()
    with pytest.raises(DatabaseUnusable) as caught:
        async with open_database(""):
            pass
    assert "DATABASE_URL" not in str(caught.value)
    assert str(tmp_path) in str(caught.value)


async def test_a_file_that_cannot_be_written_is_told_at_once(tmp_path: Path) -> None:
    (tmp_path / "radar.db").touch()
    with pytest.raises(DatabaseUnusable):
        async with asyncio.timeout(5), open_database(f"sqlite:///file:{tmp_path}/radar.db?mode=ro&uri=true"):
            pass
