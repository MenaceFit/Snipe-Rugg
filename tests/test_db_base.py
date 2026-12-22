from __future__ import annotations

from pathlib import Path

from sqlalchemy import text

from snipe_rugg.db.base import create_engine


async def test_the_file_is_set_up_for_several_tasks_and_programs_at_once(tmp_path: Path) -> None:
    """A scan saves thousands of rows while the watch reads and a second terminal
    follows a wallet: readers must not block, and writers must wait their turn."""
    engine = create_engine(f"sqlite+aiosqlite:///{tmp_path}/shared.db")
    async with engine.connect() as connection:
        journal = (await connection.execute(text("PRAGMA journal_mode"))).scalar()
        patience = (await connection.execute(text("PRAGMA busy_timeout"))).scalar()
    await engine.dispose()
    assert (journal, patience) == ("wal", 30_000)
