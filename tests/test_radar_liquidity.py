"""A price means nothing once the money has left the pool."""
from __future__ import annotations

import pytest

from snipe_rugg.evm.rpc import EvmRpc
from snipe_rugg.radar.early import swaps_of
from snipe_rugg.radar.liquidity import when_withdrawn
from snipe_rugg.radar.pools import Pool
from tests.evm_launches import DAY, HOUR, launch_market
from tests.evm_market import POOL_MANAGER, FakeMarket
from tests.evm_node import addr

BORN = 2 * DAY
LAST_TRADE = BORN + HOUR
KINDS = pytest.mark.parametrize("kind", ["v2", "v3", "v4"])


class Coin:
    def __init__(self, kind: str = "v3") -> None:
        self.market: FakeMarket = launch_market()
        self.token = self.market.token("COIN", born=BORN)
        self.id = self.market.pool(self.token, kind=kind)
        self.trade(LAST_TRADE)
        token0, token1, _ = self.market.pools[self.id]
        self.pool = Pool(self.id, POOL_MANAGER if kind == "v4" else self.id, token0, token1)

    def trade(self, block: int, pool: str | None = None, tx: str | None = None) -> str:
        return self.market.buy(addr(0x31), pool or self.id, self.token, amount=1000, spend=0.01, block=block, tx=tx)

    async def withdrawn(self) -> int | None:
        rpc: EvmRpc = self.market.rpc()
        swaps = await swaps_of(rpc, [self.pool], BORN, 3 * DAY)
        return await when_withdrawn(rpc, self.token, self.pool, swaps[-1], 3 * DAY)


@KINDS
async def test_a_pool_nobody_touched(kind: str) -> None:
    assert await Coin(kind).withdrawn() is None


@KINDS
async def test_all_the_money_left(kind: str) -> None:
    coin = Coin(kind)
    coin.market.withdraw(coin.id, block=LAST_TRADE + 600)
    assert await coin.withdrawn() == LAST_TRADE + 600


@KINDS
async def test_only_part_of_it_left(kind: str) -> None:
    coin = Coin(kind)
    coin.market.withdraw(coin.id, share=0.5, block=LAST_TRADE + 600)
    assert await coin.withdrawn() is None


async def test_it_left_little_by_little() -> None:
    coin = Coin("v4")
    for i in range(4):
        coin.market.withdraw(coin.id, share=0.25, block=LAST_TRADE + 600 + i)
    assert await coin.withdrawn() == LAST_TRADE + 603


async def test_moving_it_to_other_prices_is_not_leaving() -> None:
    coin = Coin()
    coin.market.withdraw(coin.id, block=LAST_TRADE + 600)
    coin.market.withdraw(coin.id, share=-1, block=LAST_TRADE + 601)
    assert await coin.withdrawn() is None


async def test_money_waiting_at_another_price_does_not_count() -> None:
    coin = Coin()
    coin.market.withdraw(coin.id, block=LAST_TRADE + 600, ticks=(800_000, 880_000))
    assert await coin.withdrawn() is None


async def test_liquidity_that_only_comes_for_the_trade_is_not_a_withdrawal() -> None:
    """Some V4 hooks bring the liquidity in just before each trade, and take it back."""
    coin = Coin("v4")
    tx = "0x" + "ab" * 32
    coin.market.withdraw(coin.id, share=-1, block=LAST_TRADE + 50, tx=tx)
    coin.trade(LAST_TRADE + 50, tx=tx)
    coin.market.withdraw(coin.id, block=LAST_TRADE + 50, tx=tx)
    assert await coin.withdrawn() is None


async def test_a_token_that_moved_to_another_pool_lives_on() -> None:
    """What launchpads do when a token graduates."""
    coin = Coin()
    coin.market.withdraw(coin.id, block=LAST_TRADE + 600)
    coin.trade(LAST_TRADE + 900, pool=coin.market.pool(coin.token, kind="v2"))
    assert await coin.withdrawn() is None


async def test_tokens_still_sent_around_do_not_make_it_alive() -> None:
    coin = Coin()
    coin.market.withdraw(coin.id, block=LAST_TRADE + 600)
    coin.market.transfer(coin.token, addr(0x31), addr(0x32), amount=5, block=LAST_TRADE + 900)
    assert await coin.withdrawn() == LAST_TRADE + 600
