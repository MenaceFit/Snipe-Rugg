"""The whole live watch: several chains, trouble on some, restarts, and messages people can act on."""
from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path

import pytest

from snipe_rugg.chains.registry import Registry
from snipe_rugg.db.base import create_engine, create_session_factory, init_models
from snipe_rugg.evm.blocks import BlockClock
from snipe_rugg.radar.alerts import Alert
from snipe_rugg.radar.scan import scan_chain
from snipe_rugg.radar.store import RadarStore
from snipe_rugg.radar.watch import Watch, WatchSettings
from tests.evm_launches import DAY, HOUR, SETTINGS, Launch, launch_market
from tests.evm_market import FakeMarket
from tests.evm_node import addr
from tests.evm_web import FakeWeb

ANN, BOB, CID = addr(0xA1), addr(0xB1), addr(0xC1)
NOW = 3 * DAY
PRICE = 1e-6
FAST = WatchSettings(
    poll_seconds=0.01, followed_every=0.02, outcomes_every=0.02, arrivals_every=0.02, longest_pause=0.05
)


@pytest.fixture
async def store(tmp_path: Path) -> AsyncIterator[RadarStore]:
    engine = create_engine(f"sqlite+aiosqlite:///{tmp_path}/radar.db")  # a file, as many tasks use it at once
    await init_models(engine)
    yield RadarStore(create_session_factory(engine))
    await engine.dispose()


class World:
    """Two small chains and the messages the watch sends about them."""

    def __init__(self, store: RadarStore) -> None:
        self.store = store
        self.markets = {"ink": launch_market(chain_id=57073), "abstract": launch_market(chain_id=2741)}
        self.web = FakeWeb()
        chains = [
            replace(self.web.add_chain(key, market.node), explorer=f"https://scan.{key}.test", geckoterminal=key)
            for key, market in self.markets.items()
        ]
        self.registry = Registry(chains)
        self.sent: list[Alert] = []

    @property
    def ink(self) -> FakeMarket:
        return self.markets["ink"]

    def appear(self, wallet: str, *keys: str) -> None:
        for key in keys:
            self.markets[key].node.nonces[wallet] = 12

    def coin(self, key: str = "ink", symbol: str = "COIN", **options: str) -> tuple[str, str]:
        market = self.markets[key]
        token = market.token(symbol, born=NOW - HOUR, **options)  # type: ignore[arg-type]
        pool = market.pool(token)
        market.liquidity[pool] = 10**27
        market.holdings["0x" + "0" * 40, pool] = 0
        for i in range(12):
            price = PRICE * (1 + i / 100)
            market.buy(addr(0x5000 + i), pool, token, amount=0.1 / price, spend=0.1, block=NOW - 3000 + 60 * i)
            if i % 2:
                market.sell(addr(0x5000 + i), pool, token, amount=0.05 / price, receive=0.05, block=NOW - 2990 + 60 * i)
        return token, pool

    def buy(self, wallet: str, coin: tuple[str, str], *, key: str = "ink", spend: float = 0.5, factor: float = 1.0) -> None:
        market, (token, pool) = self.markets[key], coin
        market.node.head += 5
        amount = spend / (PRICE * factor)
        market.buy(wallet, pool, token, amount=amount, spend=spend, block=market.node.head - 1)

    async def deliver(self, alert: Alert) -> None:
        self.sent.append(alert)

    def watch(self, deliver: Callable[[Alert], Awaitable[None]] | None = None, **settings: object) -> Watch:
        chosen = replace(FAST, **settings)  # type: ignore[arg-type]
        return Watch(self.web.network(), self.registry, self.store, deliver or self.deliver, chosen, now=self._now)

    def _now(self) -> float:
        return float(self.ink.node.time_of(self.ink.node.head))

    def about(self, text: str) -> list[Alert]:
        return [alert for alert in self.sent if text in alert.title + alert.text]


@pytest.fixture
def world(store: RadarStore) -> World:
    return World(store)


@pytest.fixture(autouse=True)
def _short_sleeps(monkeypatch: pytest.MonkeyPatch) -> None:
    """Nodes that fail are asked again after pauses that would last seconds."""
    sleep = asyncio.sleep

    async def shorter(seconds: float) -> None:
        await sleep(min(seconds, 0.01))

    monkeypatch.setattr(asyncio, "sleep", shorter)


async def _until(condition: Callable[[], object], seconds: float = 5.0) -> None:
    async with asyncio.timeout(seconds):
        while not condition():
            await asyncio.sleep(0.005)


async def _a_while() -> None:
    """Long enough for anything that should happen to have happened."""
    for _ in range(12):
        await asyncio.sleep(0.01)


@asynccontextmanager
async def _running(watch: Watch) -> AsyncIterator[Watch]:
    """From the moment one chain is followed and the wallets' whereabouts are known."""
    task = asyncio.create_task(watch.run())
    try:
        await _until(lambda: task.done() or (watch.ready and watch.looks))
        yield watch
        assert not task.done(), task.exception()
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_a_purchase_becomes_a_message_one_can_act_on(world: World) -> None:
    past = launch_market()
    for number in range(2):
        launch = Launch(past, number)
        launch.sell(ANN, launch.buy(ANN, minute=10), minute=180)
    rpc = past.rpc()
    await world.store.save_scan(world.registry.get(57073), await scan_chain(rpc, BlockClock(rpc), SETTINGS))  # type: ignore[arg-type]
    await world.store.follow(ANN, name="sharp one")
    coin = world.coin(symbol="PUMPKIN")
    async with _running(world.watch()):
        world.buy(ANN, coin)
        await _until(lambda: world.sent)
    [alert] = world.sent
    assert "sharp one" in alert.title
    assert "PUMPKIN" in alert.title
    assert "Ink" in alert.title
    assert "2 runners found early" in alert.text
    assert "2 won / 0 lost" in alert.text
    assert "$1.5k" in alert.text  # half a coin at 3000 dollars
    assert "ago" in alert.text
    assert "guarantee" in alert.text or "Caution" in alert.text or "DANGER" in alert.text
    assert coin[0] in alert.text
    urls = [url for _, url in alert.links]
    assert f"https://scan.ink.test/address/{coin[0]}" in urls
    assert any(url.startswith("https://www.geckoterminal.com/ink/") for url in urls)


async def test_people_agreeing_is_a_stronger_message(world: World) -> None:
    for wallet in (ANN, BOB):
        await world.store.follow(wallet)
        world.appear(wallet, "ink")
    coin = world.coin()
    async with _running(world.watch()):
        world.buy(ANN, coin)
        await _until(lambda: len(world.sent) == 1)
        world.buy(BOB, coin)
        await _until(lambda: len(world.sent) == 2)
    assert not world.sent[0].strong
    assert world.sent[1].strong
    assert "2 people" in world.sent[1].title


async def test_only_strong_messages_when_asked(world: World) -> None:
    for wallet in (ANN, BOB):
        await world.store.follow(wallet)
        world.appear(wallet, "ink")
    coin = world.coin()
    token, pool = coin
    async with _running(world.watch(only_strong=True)):
        world.buy(ANN, coin)
        await _a_while()
        assert world.sent == []
        world.buy(BOB, coin)
        await _until(lambda: world.sent)
        world.ink.node.head += 5
        world.ink.sell(ANN, pool, token, amount=0.5 / PRICE, receive=0.5, block=world.ink.node.head - 1)
        await _until(lambda: len(world.sent) == 2)
    assert world.sent[0].strong
    assert "leaving" in world.sent[1].title  # it matters now that the token was told about


async def test_a_chain_in_trouble_does_not_stop_the_others(world: World) -> None:
    await world.store.follow(ANN)
    await world.store.save_presences({(ANN, 57073): 1, (ANN, 2741): 1})
    world.markets["abstract"].node.down = True
    coin = world.coin()
    async with _running(world.watch()):
        world.buy(ANN, coin)
        await _until(lambda: world.sent)


async def test_a_chain_coming_back_is_caught_up(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("snipe_rugg.evm.rpc.SECOND_CHANCE", 0.05)
    await world.store.follow(ANN)
    world.appear(ANN, "ink")
    coin = world.coin()
    async with _running(world.watch()) as watch:
        world.ink.node.down = True
        await _until(lambda: watch.in_trouble)
        world.buy(ANN, coin)
        world.ink.node.head += HOUR
        world.ink.node.down = False
        await _until(lambda: world.sent)
        assert not watch.in_trouble
    assert "1.0 h ago" in world.sent[0].text


async def test_a_wallet_followed_while_running_is_picked_up(world: World) -> None:
    await world.store.follow(ANN)
    for wallet in (ANN, BOB):
        world.appear(wallet, "ink")
    coin = world.coin()
    async with _running(world.watch()):
        await world.store.follow(BOB, name="newcomer")
        async with asyncio.timeout(20):  # picked up in its own time, much longer on a busy machine
            while not world.about("newcomer"):
                world.buy(BOB, coin)
                await _a_while()


async def test_a_message_that_cannot_be_delivered_does_not_stop_the_watch(world: World) -> None:
    await world.store.follow(ANN)
    world.appear(ANN, "ink")
    first, second = world.coin(symbol="ONE"), world.coin(symbol="TWO")
    failures = 0

    async def deliver(alert: Alert) -> None:
        nonlocal failures
        if "ONE" in alert.title:
            failures += 1
            raise RuntimeError("the chat app is down")
        world.sent.append(alert)

    async with _running(world.watch(deliver)):
        world.buy(ANN, first)
        await _until(lambda: failures)
        world.buy(ANN, second)
        await _until(lambda: world.sent)


async def test_restarting_repeats_nothing(world: World) -> None:
    await world.store.follow(ANN)
    world.appear(ANN, "ink")
    coin, other = world.coin(symbol="ONE"), world.coin(symbol="TWO")
    async with _running(world.watch()):
        world.buy(ANN, coin)
        await _until(lambda: world.sent)
    world.sent.clear()
    async with _running(world.watch()):
        world.buy(ANN, other)
        await _until(lambda: world.sent)
        await _a_while()
    assert [("TWO" in alert.title) for alert in world.sent] == [True]


async def test_what_happened_before_the_start_comes_as_one_digest(world: World) -> None:
    for wallet in (ANN, BOB):
        await world.store.follow(wallet)
        world.appear(wallet, "ink")
    one, two = world.coin(symbol="ONE"), world.coin(symbol="TWO")
    world.buy(ANN, one)
    world.buy(BOB, one)
    world.buy(ANN, two)
    world.ink.node.head += 3 * HOUR
    async with _running(world.watch()):
        await _until(lambda: world.sent)
        await _a_while()
    [digest] = world.sent
    assert digest.text.index("ONE") < digest.text.index("TWO")  # two people first
    assert "2 people" in digest.text


async def test_somebody_leaving(world: World) -> None:
    await world.store.follow(ANN)
    world.appear(ANN, "ink")
    token, pool = coin = world.coin()
    async with _running(world.watch()):
        world.buy(ANN, coin)
        await _until(lambda: len(world.sent) == 1)
        market = world.ink
        market.node.head += 5
        market.sell(ANN, pool, token, amount=0.5 / PRICE, receive=1.5, block=market.node.head - 1)
        await _until(lambda: world.about("is leaving"))  # the climb may be told as well, before or after
    [alert] = world.about("is leaving")
    assert "x3.0" in alert.text


async def test_a_wallet_buying_everything_is_muted_unless_others_agree(world: World) -> None:
    for wallet in (ANN, BOB):
        await world.store.follow(wallet)
        world.appear(wallet, "ink")
    coins = [world.coin(symbol=f"N{i}") for i in range(6)]
    async with _running(world.watch(max_buys_per_hour=3)):
        for coin in coins:
            world.buy(ANN, coin)
            await _a_while()
        await _until(lambda: len(world.sent) >= 4)
        await _a_while()
        assert len(world.sent) == 4
        assert "too many tokens" in world.sent[-1].text
        world.buy(BOB, coins[5])
        await _until(lambda: len(world.sent) == 5)
    assert world.sent[-1].strong


# -- new chains ------------------------------------------------------------------------------


async def test_a_first_transaction_on_a_chain_is_told(world: World) -> None:
    """Good wallets moving to a chain nobody talks about: the earliest sign there is."""
    for wallet in (ANN, BOB):
        await world.store.follow(wallet)
        world.appear(wallet, "ink")
    async with _running(world.watch()):
        assert world.sent == []  # where they already were is not news
        world.appear(ANN, "abstract")
        await _until(lambda: world.sent)
        await _a_while()
    [alert] = world.sent
    assert "Abstract" in alert.title
    assert "scan abstract" in alert.text


async def test_the_new_chain_is_watched_from_then_on(world: World) -> None:
    await world.store.follow(ANN)
    world.appear(ANN, "ink")
    coin = world.coin("abstract")
    async with _running(world.watch()) as watch:
        world.appear(ANN, "abstract")
        await _until(lambda: 2741 in watch.ready)
        world.buy(ANN, coin, key="abstract")
        await _until(lambda: world.about("COIN"))


async def test_wallets_seen_only_on_major_chains_do_not_start_a_watch_there(world: World) -> None:
    """Everybody already watches those, and good wallets nearly all use them."""
    base = launch_market(chain_id=8453)
    world.registry = Registry([*world.registry, world.web.add_chain("base", base.node)])
    await world.store.follow(ANN)
    world.appear(ANN, "ink")
    base.node.nonces[ANN] = 400
    async with _running(world.watch()) as watch:
        await _a_while()
        assert watch.ready == {57073}
    async with _running(world.watch(major_chains=True)) as watch:
        await _until(lambda: watch.ready == {57073, 8453})


async def test_only_the_most_promising_chains_when_there_are_many(world: World) -> None:
    for wallet in (ANN, BOB):
        await world.store.follow(wallet)
        world.appear(wallet, "ink")
    world.appear(ANN, "abstract")
    async with _running(world.watch(max_chains=1)) as watch:
        await _a_while()
        assert watch.ready == {57073}


async def test_unfollowing_everybody_stops_the_reading(world: World) -> None:
    await world.store.follow(ANN)
    world.appear(ANN, "ink")
    async with _running(world.watch()) as watch:
        await world.store.unfollow(ANN)
        await _until(lambda: not watch.ready)


# -- afterwards ------------------------------------------------------------------------------


async def test_what_became_of_an_alert_is_measured(world: World) -> None:
    await world.store.follow(ANN)
    world.appear(ANN, "ink")
    token, pool = coin = world.coin()
    async with _running(world.watch()):
        world.buy(ANN, coin)
        await _until(lambda: world.sent)
        market = world.ink
        market.node.head += HOUR
        for i in range(6):
            market.buy(addr(0x8000 + i), pool, token, amount=0.1 / (4 * PRICE), spend=0.1, block=market.node.head - 100 + i)

        async def measured() -> bool:
            [record] = await world.store.alerts()
            return record.follow_up is not None and "1h" in record.follow_up.marks

        async with asyncio.timeout(5):
            while not await measured():
                await asyncio.sleep(0.01)
    [record] = await world.store.alerts()
    assert record.follow_up is not None
    assert record.follow_up.peak == pytest.approx(4, rel=0.15)


async def test_a_climb_after_the_alert_is_told_once_per_step(world: World) -> None:
    """In blind tests the good tokens climbed high, then fell to nothing: when to sell is the question."""
    await world.store.follow(ANN)
    world.appear(ANN, "ink")
    coin = world.coin()
    async with _running(world.watch()):
        world.buy(ANN, coin)
        await _until(lambda: world.about("bought COIN"))
        for i in range(6):
            world.buy(addr(0x6000 + i), coin, factor=2.6)
        await _until(lambda: world.about("COIN on Ink reached x2"))
        await _a_while()
        assert len(world.about("reached")) == 1
        for i in range(6):
            world.buy(addr(0x6100 + i), coin, factor=12)
        await _until(lambda: world.about("COIN on Ink reached x10"))
        await _a_while()
    assert [alert.facts["step"] for alert in world.about("reached")] == [2, 10]  # x5 was passed on the way


async def test_liquidity_withdrawn_after_an_alert_is_told(world: World) -> None:
    await world.store.follow(ANN)
    world.appear(ANN, "ink")
    coin = world.coin()
    async with _running(world.watch()):
        world.buy(ANN, coin)
        await _until(lambda: world.about("bought COIN"))
        await _until(lambda: world.about("bought COIN"))
        world.ink.node.head += 5
        world.ink.withdraw(coin[1], block=world.ink.node.head - 1)
        await _until(lambda: world.about("liquidity of COIN was withdrawn"))
        await _a_while()
    assert len(world.about("was withdrawn")) == 1


async def test_steps_already_told_are_not_told_after_a_restart(world: World) -> None:
    await world.store.follow(ANN)
    world.appear(ANN, "ink")
    coin = world.coin()
    async with _running(world.watch()):
        world.buy(ANN, coin)
        await _until(lambda: world.about("bought COIN"))
        for i in range(6):
            world.buy(addr(0x6000 + i), coin, factor=3)
        await _until(lambda: world.about("reached x2"))
    async with _running(world.watch()):
        await _a_while()
    assert len(world.about("reached")) == 1


async def test_an_alert_also_carries_its_facts(world: World) -> None:
    """For whoever shows it otherwise than as this text."""
    await world.store.follow(ANN, name="ann")
    world.appear(ANN, "ink")
    coin = world.coin()
    async with _running(world.watch()):
        world.buy(ANN, coin)
        await _until(lambda: world.about("bought COIN"))
    [alert] = world.about("bought COIN")
    facts = alert.facts
    assert (facts["topic"], facts["chain"], facts["symbol"], facts["token"]) == ("buy", "ink", "COIN", coin[0])
    assert facts["wallets"] == [{"wallet": ANN, "name": "ann", "runners": 0, "best": None, "wins": 0, "losses": 0, "score": None, "labels": []}]
    assert facts["age"] is not None and facts["safety"]["checks"]
