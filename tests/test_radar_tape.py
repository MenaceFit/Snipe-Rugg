from __future__ import annotations

import pytest

from snipe_rugg.evm.blocks import BlockClock
from snipe_rugg.radar.tape import record_tape
from tests.evm_market import WETH, FakeMarket
from tests.evm_node import addr

DAY = 86_400


async def _tape(market: FakeMarket, **options: object):  # type: ignore[no-untyped-def]
    rpc = market.rpc()
    return await record_tape(rpc, BlockClock(rpc), **options)  # type: ignore[arg-type]


async def test_the_tape_covers_the_whole_period_with_few_calls() -> None:
    market = FakeMarket(head=4 * DAY)
    pool = market.pool(token := market.token("RUN"))
    for block in range(DAY, 4 * DAY, 30):
        market.buy(addr(9), pool, token, amount=1, spend=1, block=block)
    tape = await _tape(market, lookback=3 * DAY, samples=72)
    assert len(tape.windows) == 72
    assert tape.windows[0].from_block == pytest.approx(DAY, abs=5)
    assert tape.windows[-1].to_block > 4 * DAY - 3_700
    assert all(window.swaps for window in tape.windows)
    assert market.node.count("eth_getLogs") < 90
    middle = tape.windows[36]
    assert middle.timestamp == pytest.approx(market.node.time_of(middle.from_block), abs=2)


async def test_busy_chains_get_shorter_samples() -> None:
    market = FakeMarket(head=2 * DAY, block_time=1.0)
    pool = market.pool(token := market.token("BUSY"))
    for block in range(2 * DAY - 4000, 2 * DAY):
        for _ in range(10):
            market.buy(addr(9), pool, token, amount=1, spend=1, block=block)
    tape = await _tape(market, lookback=3600, samples=10, target_swaps=100)
    assert max(len(window.swaps) for window in tape.windows) <= 200


async def test_a_node_that_forgot_the_beginning_still_gives_the_rest() -> None:
    market = FakeMarket(head=4 * DAY, history_floor=2 * DAY)
    pool = market.pool(token := market.token("RUN"))
    market.buy(addr(9), pool, token, amount=1, spend=1, block=4 * DAY - 10)
    tape = await _tape(market, lookback=3 * DAY, samples=30)
    assert 0 < len(tape.windows) < 30
    assert tape.missed == 30 - len(tape.windows)
    assert tape.windows[0].from_block > 2 * DAY


async def test_the_period_can_end_in_the_past() -> None:
    market = FakeMarket(head=4 * DAY)
    pool = market.pool(token := market.token("OLD"), WETH)
    market.buy(addr(9), pool, token, amount=1, spend=1, block=4 * DAY - 10)
    tape = await _tape(market, lookback=DAY, samples=24, until=market.node.time_of(3 * DAY))
    assert tape.windows[-1].to_block <= 3 * DAY
    assert tape.windows[0].from_block == pytest.approx(2 * DAY, abs=5)
