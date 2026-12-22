"""One command that finds the chains, the runners, the wallets, and follows them."""
from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from snipe_rugg.chains.registry import Registry
from snipe_rugg.db.base import create_engine, create_session_factory, init_models
from snipe_rugg.radar.alerts import Alert
from snipe_rugg.radar.autopilot import Autopilot, AutopilotSettings, keep_going
from snipe_rugg.radar.service import Radar
from snipe_rugg.radar.store import RadarStore
from tests.evm_launches import SETTINGS, Launch, launch_market
from tests.evm_market import FakeMarket
from tests.evm_node import addr
from tests.evm_web import FakeWeb

SHARP = addr(0x5A)


class Bench:
    def __init__(self, store: RadarStore, folder: Path) -> None:
        self.store = store
        self.web = FakeWeb()
        self.markets: dict[str, FakeMarket] = {}
        self.registry = Registry([])
        self.news: list[str] = []
        self.alerts: list[Alert] = []
        self._folder = folder

    def chain(self, key: str, chain_id: int, *, runners: int = 0) -> FakeMarket:
        market = self.markets[key] = launch_market(chain_id=chain_id)
        for number in range(runners):
            launch = Launch(market, number)
            launch.sell(SHARP, launch.buy(SHARP, minute=10), minute=180)
        self.registry.add(self.web.add_chain(key, market.node))
        return market

    def autopilot(self, **settings: float) -> Autopilot:
        radar = Radar(self.web.network(), self.registry, self.store, SETTINGS, chains_file=self._folder / "chains.json")

        async def deliver(alert: Alert) -> None:
            self.alerts.append(alert)

        return Autopilot(radar, deliver, AutopilotSettings(**settings), report=self.news.append)  # type: ignore[arg-type]


@pytest.fixture
async def bench(tmp_path: Path) -> AsyncIterator[Bench]:
    engine = create_engine(f"sqlite+aiosqlite:///{tmp_path}/radar.db")
    await init_models(engine)
    yield Bench(RadarStore(create_session_factory(engine)), tmp_path)
    await engine.dispose()


async def test_a_round_scans_what_moves_and_follows_the_best(bench: Bench) -> None:
    bench.chain("ink", 57073, runners=3)
    bench.chain("quiet", 5)  # only its dollar pool trades
    scanned = await bench.autopilot().round()
    assert [chain.key for chain in scanned] == ["ink"]
    assert [f.wallet for f in await bench.store.followed()] == [SHARP]
    assert any("3 runners" in line for line in bench.news)


async def test_each_round_is_summed_up(bench: Bench) -> None:
    bench.chain("ink", 57073, runners=3)
    await bench.autopilot().round()
    [summary] = bench.alerts
    assert summary.title == "3 runners found on 1 chain"
    assert "Ink: 3 runners, the best RUN" in summary.text
    assert "Following 1 person." in summary.text
    await bench.autopilot().round()  # nothing new to scan
    assert len(bench.alerts) == 1


async def test_a_chain_scanned_lately_is_left_alone(bench: Bench) -> None:
    bench.chain("ink", 57073, runners=3)
    await bench.autopilot().round()
    assert await bench.autopilot().round() == []
    assert [chain.key for chain in await bench.autopilot(rescan_hours=0).round()] == ["ink"]


async def test_a_chain_that_fails_does_not_stop_the_round(bench: Bench, monkeypatch: pytest.MonkeyPatch) -> None:
    bench.chain("ink", 57073, runners=3)
    bench.chain("sick", 5, runners=3)
    scan = Radar.scan

    async def sometimes(self: Radar, chain: object, **options: object) -> object:
        if getattr(chain, "key", "") == "sick":
            raise RuntimeError("one of its tokens breaks everything")
        return await scan(self, chain, **options)  # type: ignore[arg-type]

    monkeypatch.setattr(Radar, "scan", sometimes)
    assert [chain.key for chain in await bench.autopilot().round()] == ["ink"]
    assert any("sick" in line and "failed" in line for line in bench.news)
    assert await bench.store.followed()


async def test_a_search_asked_by_somebody_goes_between_its_own(bench: Bench) -> None:
    for number, key in enumerate(("ink", "soneium")):
        bench.chain(key, 57073 + number, runners=1)
    pilot = bench.autopilot()
    round_ = asyncio.create_task(pilot.round())
    while not any("reading" in line for line in bench.news):  # in the middle of the first scan
        await asyncio.sleep(0)
    async with asyncio.timeout(20), pilot.radar.search:
        assert len(await bench.store.last_scans()) == 1
    assert len(await round_) == 2


async def test_the_chains_its_wallets_use_are_scanned_too(bench: Bench) -> None:
    """Good wallets often are on a chain before it gets hot."""
    bench.chain("ink", 57073, runners=3)
    bench.chain("early", 5, runners=1)
    await bench.store.follow(SHARP)
    await bench.store.save_presences({(SHARP, 5): 12})
    assert {chain.key for chain in await bench.autopilot(chains_per_round=1).round()} == {"ink", "early"}


async def test_hand_picked_wallets_are_kept(bench: Bench) -> None:
    bench.chain("ink", 57073, runners=3)
    friend = addr(0xF0)
    await bench.store.follow(friend, name="friend")
    await bench.autopilot().round()
    assert {f.wallet for f in await bench.store.followed()} == {friend, SHARP}


async def test_everything_runs_from_one_command(bench: Bench, monkeypatch: pytest.MonkeyPatch) -> None:
    market = bench.chain("ink", 57073, runners=3)
    sleep = asyncio.sleep
    monkeypatch.setattr(asyncio, "sleep", lambda seconds: sleep(min(seconds, 0.02)))
    running = asyncio.create_task(bench.autopilot().run())
    try:
        async with asyncio.timeout(20):
            while not await bench.store.followed():
                await sleep(0.02)
            while not any("following 1 wallet" in line and "wallets" not in line for line in bench.news):
                await sleep(0.02)
            head = market.node.head
            token = market.token("FRESH", born=head - 500)
            pool = market.pool(token)
            market.buy(SHARP, pool, token, amount=1000, spend=0.5, block=head + 1)
            market.node.head = head + 5
            while not any("FRESH" in alert.plain() for alert in bench.alerts):
                await sleep(0.02)
    finally:
        running.cancel()
        await asyncio.gather(running, return_exceptions=True)


async def test_what_stops_starts_again() -> None:
    """The bot it runs in has other things to do than to stop with it."""
    starts: list[int] = []
    enough = asyncio.Event()

    async def job() -> None:
        starts.append(1)
        if len(starts) == 3:
            enough.set()
            await asyncio.sleep(60)
        if len(starts) == 1:
            raise RuntimeError("something nobody thought of")

    running = asyncio.create_task(keep_going(job, pause=0))
    async with asyncio.timeout(5):
        await enough.wait()
    running.cancel()
    assert len(starts) == 3
