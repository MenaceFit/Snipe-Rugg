"""Following wallets on one chain, block after block, through nodes that lag and fail."""
from __future__ import annotations

import pytest

from snipe_rugg.chains.models import Chain
from snipe_rugg.evm.rpc import EvmRpc, EvmRpcError
from snipe_rugg.radar.desk import Desk, Kind
from snipe_rugg.radar.watcher import ChainWatcher, WatchSettings
from tests.evm_launches import DAY, HOUR, launch_market
from tests.evm_market import FakeMarket
from tests.evm_node import addr

ANN, BOB, STRANGER = addr(0xA1), addr(0xB1), addr(0x666)
NOW = 3 * DAY
INK = Chain(57073, "ink", "Ink", "ETH", ("https://node.test",))
PRICE = 1e-6


def _watcher(market: FakeMarket) -> ChainWatcher:
    rpc = EvmRpc(INK.rpc_urls, client=market.node.client(), initial_rate=100_000, max_rate=100_000)
    return ChainWatcher(INK, rpc, Desk(), WatchSettings())


def _coin(market: FakeMarket, symbol: str = "COIN") -> tuple[str, str]:
    token = market.token(symbol, born=NOW - HOUR)
    return token, market.pool(token)


async def test_a_purchase_is_seen_as_it_happens() -> None:
    market = launch_market()
    token, pool = _coin(market)
    watcher = _watcher(market)
    assert await watcher.start({ANN: False}) == []
    market.buy(ANN, pool, token, amount=0.5 / PRICE, spend=0.5, block=NOW + 10)
    market.node.head = NOW + 12
    [signal] = await watcher.poll({ANN: False})
    assert (signal.kind, signal.token, signal.wallets) == (Kind.BUY, token, (ANN,))
    assert signal.trade.coins == pytest.approx(0.5)
    assert signal.trade.timestamp == market.node.time_of(NOW + 10)
    market.node.head = NOW + 20
    assert await watcher.poll({ANN: False}) == []


async def test_the_time_of_a_trade_is_its_blocks_even_when_blocks_are_irregular() -> None:
    """Quiet chains make a block when there is something to put in it."""
    market = launch_market()
    token, pool = _coin(market)
    watcher = _watcher(market)
    await watcher.start({ANN: False})
    regular = market.node.time_of
    market.node.time_of = lambda block: regular(block) + 5000 * max(0, block - NOW)  # type: ignore[method-assign]
    market.buy(ANN, pool, token, amount=0.5 / PRICE, spend=0.5, block=NOW + 3)
    market.node.head = NOW + 5
    [signal] = await watcher.poll({ANN: False})
    assert (signal.trade.timestamp, signal.trade.block) == (market.node.time_of(NOW + 3), NOW + 3)


async def test_a_purchase_made_by_a_stranger_for_the_wallet_is_a_bait() -> None:
    market = launch_market()
    token, pool = _coin(market)
    watcher = _watcher(market)
    await watcher.start({ANN: False, BOB: True})
    for i, wallet in enumerate((ANN, BOB)):
        market.buy(
            STRANGER, pool, token, amount=0.5 / PRICE, spend=0.5, block=NOW + 10 + i, split={wallet: 1.0}, sender=STRANGER
        )
    market.node.head = NOW + 12
    [signal] = await watcher.poll({ANN: False, BOB: True})
    assert signal.wallets == (BOB,)  # the one known to trade through a bot that sends for its users


async def test_what_a_lagging_node_did_not_have_yet_is_caught_later() -> None:
    market = launch_market()
    token, pool = _coin(market)
    watcher = _watcher(market)
    await watcher.start({ANN: False})
    market.node.head = NOW + 12
    assert await watcher.poll({ANN: False}) == []
    market.buy(ANN, pool, token, amount=0.5 / PRICE, spend=0.5, block=NOW + 10)  # already "read"
    market.node.head = NOW + 15
    assert [s.kind for s in await watcher.poll({ANN: False})] == [Kind.BUY]
    market.node.head = NOW + 18
    assert await watcher.poll({ANN: False}) == []


async def test_dust_is_not_a_purchase() -> None:
    market = launch_market()
    token, pool = _coin(market)
    watcher = _watcher(market)
    await watcher.start({ANN: False})
    market.buy(ANN, pool, token, amount=0.001 / PRICE, spend=0.001, block=NOW + 10)  # 3 dollars
    market.node.head = NOW + 12
    assert await watcher.poll({ANN: False}) == []


async def test_the_last_hours_are_read_at_the_start() -> None:
    market = launch_market()
    token, pool = _coin(market)
    market.buy(ANN, pool, token, amount=0.5 / PRICE, spend=0.5, block=NOW - 1000)
    market.buy(BOB, pool, token, amount=0.5 / PRICE, spend=0.5, block=NOW - 900)
    signals = await _watcher(market).start({ANN: False, BOB: False})
    assert [s.kind for s in signals] == [Kind.BUY, Kind.CONVERGENCE]


async def test_nothing_is_lost_when_the_node_fails_for_a_while(monkeypatch: pytest.MonkeyPatch) -> None:
    async def instant(_seconds: float) -> None:
        return None

    monkeypatch.setattr("snipe_rugg.evm.rpc.asyncio.sleep", instant)
    market = launch_market()
    token, pool = _coin(market)
    watcher = _watcher(market)
    await watcher.start({ANN: False})
    market.buy(ANN, pool, token, amount=0.5 / PRICE, spend=0.5, block=NOW + 10)
    market.node.head = NOW + 12
    market.node.down = True
    with pytest.raises(EvmRpcError):
        await watcher.poll({ANN: False})
    market.node.down = False
    market.node.head = NOW + 600
    assert [s.kind for s in await watcher.poll({ANN: False})] == [Kind.BUY]


async def test_a_node_answering_from_the_past_is_ignored() -> None:
    market = launch_market()
    _coin(market)
    watcher = _watcher(market)
    await watcher.start({ANN: False})
    market.node.head = NOW - 50
    assert await watcher.poll({ANN: False}) == []


async def test_a_wallet_followed_later_is_watched_from_then_on() -> None:
    market = launch_market()
    token, pool = _coin(market)
    watcher = _watcher(market)
    await watcher.start({ANN: False})
    market.buy(BOB, pool, token, amount=0.5 / PRICE, spend=0.5, block=NOW + 10)
    market.node.head = NOW + 12
    assert [s.wallets for s in await watcher.poll({ANN: False, BOB: False})] == [(BOB,)]


async def test_nobody_to_follow_costs_nothing() -> None:
    market = launch_market()
    watcher = _watcher(market)
    await watcher.start({ANN: False})
    market.node.head = NOW + 12
    before = market.node.count("eth_getLogs")
    assert await watcher.poll({}) == []
    assert market.node.count("eth_getLogs") == before
