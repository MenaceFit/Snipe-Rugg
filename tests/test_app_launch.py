"""Starting the window: once, whatever happened the last time."""
from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import pytest

from snipe_rugg.app import launch
from snipe_rugg.chains.registry import Registry
from snipe_rugg.db.base import create_engine, create_session_factory, init_models
from snipe_rugg.radar.service import Radar
from snipe_rugg.radar.store import RadarStore
from tests.evm_web import FakeWeb


@pytest.fixture
async def radar(tmp_path: Path) -> AsyncIterator[Radar]:
    engine = create_engine(f"sqlite+aiosqlite:///{tmp_path}/radar.db")
    await init_models(engine)
    yield Radar(FakeWeb().network(), Registry([]), RadarStore(create_session_factory(engine)))
    await engine.dispose()


@asynccontextmanager
async def _started(radar: Radar, folder: Path, opened: list[str]) -> AsyncIterator[asyncio.Task[None]]:
    task = asyncio.create_task(launch.serve(radar, folder, opened.append, port=0))
    async with asyncio.timeout(10):
        while not opened:
            assert not task.done(), task.exception()
            await asyncio.sleep(0.01)
    try:
        yield task
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_a_second_start_shows_the_first_window_again(radar: Radar, tmp_path: Path) -> None:
    opened: list[str] = []
    assert await launch.find_running(tmp_path) is None
    async with _started(radar, tmp_path, opened):
        async with httpx.AsyncClient(trust_env=False) as client:
            assert (await client.get(opened[0])).status_code == 200
        assert opened[0].startswith("http://127.0.0.1:")
        assert await launch.find_running(tmp_path) == opened[0]
    assert await launch.find_running(tmp_path) is None


async def test_what_a_crash_left_behind_is_ignored(tmp_path: Path) -> None:
    note = tmp_path / launch.NOTE
    for left in ('{"port": 9, "key": "k"}', "{", '{"port": "x"}', "[]"):
        note.write_text(left)
        assert await launch.find_running(tmp_path) is None


async def test_quitting_from_the_page_ends_the_program(radar: Radar, tmp_path: Path) -> None:
    opened: list[str] = []
    async with _started(radar, tmp_path, opened) as task:
        key = json.loads((tmp_path / launch.NOTE).read_text())["key"]
        async with httpx.AsyncClient(trust_env=False) as client:
            answer = await client.post(f"{opened[0]}api/quit", headers={"X-Snipe-Rugg-Key": key})
        assert answer.status_code == 200
        async with asyncio.timeout(10):
            await task
    assert not (tmp_path / launch.NOTE).exists()


async def test_a_busy_port_is_no_obstacle(radar: Radar, tmp_path: Path) -> None:
    server = await asyncio.start_server(lambda r, w: None, "127.0.0.1", 0)
    busy = server.sockets[0].getsockname()[1]
    opened: list[str] = []
    task = asyncio.create_task(launch.serve(radar, tmp_path, opened.append, port=busy))
    async with asyncio.timeout(10):
        while not opened:
            await asyncio.sleep(0.01)
    assert f":{busy}/" not in opened[0]
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    server.close()


def test_the_window_has_no_browser_bars_when_edge_is_there(tmp_path: Path) -> None:
    edge = tmp_path / "Microsoft/Edge/Application/msedge.exe"
    edge.parent.mkdir(parents=True)
    edge.touch()
    assert launch.window_command("http://127.0.0.1:1/", {"ProgramFiles": str(tmp_path)}) == [str(edge), "--app=http://127.0.0.1:1/"]
    assert launch.window_command("http://127.0.0.1:1/", {}) is None
