"""Which chains are worth a scan right now?"""
from __future__ import annotations

import asyncio
from dataclasses import replace

from snipe_rugg.radar.hot import rank_chains
from snipe_rugg.radar.settings import RadarSettings
from tests.evm_market import USDC, WETH, FakeMarket, climb, run_up
from tests.evm_node import FakeNode, addr
from tests.evm_web import FakeWeb

DAY, HOUR = 86_400, 3600
LAUNCH = 3e-9
QUICK = RadarSettings(lookback_days=2, samples=24, min_buyers=10, min_volume_usd=0)


def _market(chain_id: int, *, every: int = 600, from_day: int = 1, **options: int) -> FakeMarket:
    market = FakeMarket(chain_id=chain_id, head=3 * DAY, **options)
    usdc = market.pool(USDC, WETH)
    for block in range(from_day * DAY, 3 * DAY, every):
        market.buy(addr(0x999), usdc, USDC, amount=3000, spend=1, block=block)
    return market


def _launch(market: FakeMarket, name: str, *, top: float, born: int, first_trader: int) -> None:
    token = market.token(name, born=born)
    prices = climb(LAUNCH, top * LAUNCH, 200, hold=100)
    run_up(market, market.pool(token), token, start=born + 30, prices=prices, first_trader=first_trader)


async def test_chains_where_tokens_take_off_come_first() -> None:
    web = FakeWeb()
    calm, hot, flat = _market(1), _market(2), _market(3)
    _launch(hot, "MOON", top=60, born=2 * DAY, first_trader=0x10000)
    _launch(hot, "MARS", top=30, born=2 * DAY + 3 * HOUR, first_trader=0x20000)
    _launch(flat, "MEH", top=1.2, born=2 * DAY, first_trader=0x10000)
    chains = [web.add_chain("calm", calm.node), web.add_chain("flat", flat.node), web.add_chain("hot", hot.node)]
    ranking = await rank_chains(web.network(), chains, QUICK)
    assert [heat.chain.key for heat in ranking.heats] == ["hot", "flat", "calm"]
    best = ranking.heats[0]
    assert best.new_tokens == 2
    assert {token.symbol for token, _ in best.movers} == {"MOON", "MARS"}
    assert best.movers[0][1] > best.movers[1][1] > 5
    assert 30_000 < best.usd_per_day < 60_000  # two launches of 15 coins each, sells included, over two days


def _still(market: FakeMarket, name: str, *, born: int, price: float, spend: float, first_trader: int) -> None:
    """A token whose price never moves, traded now and then from noon of the first day on."""
    token = market.token(name, born=born)
    pool = market.pool(token)
    for i in range(40):
        market.buy(addr(first_trader + i), pool, token, amount=spend / price, spend=spend, block=DAY + 12 * HOUR + i * HOUR)


async def test_no_climb_is_made_up_where_nodes_forgot_the_past() -> None:
    """Seen live on BTTC: "TRX x183,014", for an old token that never moved. Nobody
    could tell its age, and it was worth more than the dust traded there."""
    web = FakeWeb()
    market = _market(1, state_floor=3 * DAY - 200)
    for i in range(6):
        _still(market, f"DUST{i}", born=50, price=LAUNCH * (i + 1), spend=0.1, first_trader=0x10000 * (i + 1))
    _still(market, "TRX", born=50, price=LAUNCH * 5000, spend=0.1, first_trader=0x90000)
    [heat] = (await rank_chains(web.network(), [web.add_chain("old", market.node)], QUICK)).heats
    assert heat.tokens == 7
    assert heat.movers == []
    assert heat.new_tokens is None  # rather than a guess


async def test_dust_does_not_tell_what_a_launch_is_worth() -> None:
    """Seen live on Stable: tokens nobody buys, next to which any other looks like a rocket."""
    web = FakeWeb()
    market = _market(1)
    for i in range(6):
        _still(market, f"DUST{i}", born=DAY + 6 * HOUR, price=LAUNCH, spend=1e-5, first_trader=0x10000 * (i + 1))
    _still(market, "FEFER", born=DAY + 6 * HOUR, price=LAUNCH * 50, spend=0.5, first_trader=0x90000)
    settings = replace(QUICK, min_volume_usd=1000)
    [heat] = (await rank_chains(web.network(), [web.add_chain("small", market.node)], settings)).heats
    assert heat.new_tokens == 7
    assert heat.movers == []


async def test_a_chain_waking_up_shows_its_momentum() -> None:
    web = FakeWeb()
    steady = _market(1)
    waking = _market(2, every=3600)
    pool = waking.pool(waking.token("OLD"))
    token = next(t for t in waking.pools[pool][:2] if t != WETH)
    for block in range(2 * DAY + 1, 3 * DAY, 100):
        waking.buy(addr(0x77), pool, token, amount=1000, spend=0.01, block=block)
    ranking = await rank_chains(web.network(), [web.add_chain("steady", steady.node), web.add_chain("waking", waking.node)], QUICK)
    by_key = {heat.chain.key: heat for heat in ranking.heats}
    assert by_key["waking"].momentum > 5
    assert 0.7 < by_key["steady"].momentum < 1.4


async def test_silent_and_dead_chains_are_told_apart() -> None:
    web = FakeWeb()
    silent, dead = web.add_chain("silent", FakeNode(chain_id=1, head=3 * DAY)), web.add_chain("dead", FakeNode(chain_id=2))
    del web.nodes["https://dead.test"]
    ranking = await asyncio.wait_for(rank_chains(web.network(), [silent, dead], QUICK, seconds_per_chain=1.0), 10)
    assert [heat.chain.key for heat in ranking.heats] == []
    assert [chain.key for chain in ranking.silent] == ["silent"]
    assert [chain.key for chain in ranking.unreachable] == ["dead"]
