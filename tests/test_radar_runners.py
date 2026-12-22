from __future__ import annotations

import pytest

from snipe_rugg.evm.blocks import BlockClock
from snipe_rugg.radar.runners import Hunt, RadarSettings, hunt_runners
from tests.evm_market import USDC, WETH, FakeMarket, climb, run_up
from tests.evm_node import addr

DAY, HOUR = 86_400, 3600
SETTINGS = RadarSettings(lookback_days=2, samples=48, min_buyers=10, min_volume_usd=0)
LAUNCH = 3e-9  # a billion tokens worth 3 coins


async def _hunt(market: FakeMarket, settings: RadarSettings = SETTINGS) -> Hunt:
    rpc = market.rpc()
    return await hunt_runners(rpc, BlockClock(rpc), settings)


def _market(**options: object) -> FakeMarket:
    market = FakeMarket(head=3 * DAY, **options)
    usdc = market.pool(USDC, WETH)
    for block in range(DAY, 3 * DAY, 600):  # a chain is never silent
        market.buy(addr(0x999), usdc, USDC, amount=3000, spend=1, block=block)
    return market


async def test_a_token_that_took_off_is_found_with_its_story() -> None:
    market = _market()
    creator, born = addr(0xDE), DAY + 10 * HOUR
    token = market.token("INKU", born=born, creator=creator)
    pool = market.pool(token)
    run_up(market, pool, token, start=born + 30, prices=climb(LAUNCH, 40 * LAUNCH, 300, hold=70))
    run_up(market, pool, token, start=born + 7 * HOUR, prices=[10 * LAUNCH] * 400, first_trader=0x20000)
    hunt = await _hunt(market)
    [runner] = hunt.runners
    assert runner.token.symbol == "INKU"
    assert runner.multiple == pytest.approx(40, rel=0.15)
    assert runner.born_block == born
    assert runner.creator == creator
    assert runner.is_new
    assert runner.now_vs_peak == pytest.approx(0.25, rel=0.15)
    assert runner.peak_value == pytest.approx(120, rel=0.15)  # coins, for the whole supply
    assert runner.peak_time == pytest.approx(market.node.time_of(born + 300 * 60), abs=HOUR)


async def test_only_purchases_far_below_the_peak_are_early() -> None:
    market = _market()
    born = DAY + 10 * HOUR
    token = market.token("RUN", born=born)
    buyers = run_up(market, market.pool(token), token, start=born + 30, prices=climb(LAUNCH, 27 * LAUNCH, 300, hold=70))
    [runner] = (await _hunt(market)).runners
    early = [buy.wallet for buy in runner.early_buys]
    assert early == buyers[: len(early)]
    assert len(early) == pytest.approx(200, abs=12)  # up to a third of the peak: two thirds of the way in log scale
    assert all(buy.price <= runner.peak_price / 3 for buy in runner.early_buys)


async def test_steady_tokens_are_not_runners() -> None:
    market = _market()
    token = market.token("FLAT", born=DAY + HOUR)
    run_up(market, market.pool(token), token, start=DAY + 2 * HOUR, prices=climb(LAUNCH, 1.8 * LAUNCH, 900))
    hunt = await _hunt(market)
    assert hunt.runners == []
    assert hunt.tokens_seen == 1


async def test_a_pump_that_happened_between_two_samples_is_still_found() -> None:
    """Every sample already shows the high price; only the token's first trades tell."""
    market = _market()
    born = DAY + 10 * HOUR + 200
    token = market.token("FAST", born=born)
    pool = market.pool(token)
    run_up(market, pool, token, start=born + 5, prices=climb(LAUNCH, 30 * LAUNCH, 60), every=20)
    run_up(market, pool, token, start=born + 1300, prices=[30 * LAUNCH] * 300, first_trader=0x20000, every=60)
    [runner] = (await _hunt(market)).runners
    assert runner.multiple == pytest.approx(30, rel=0.2)


async def test_an_old_token_waking_up_is_a_runner_too() -> None:
    market = _market()
    token = market.token("SLEEPY", born=50)
    pool = market.pool(token)
    run_up(market, pool, token, start=DAY, prices=[LAUNCH] * 200, every=600)
    accumulated = run_up(market, pool, token, start=2 * DAY + 10 * HOUR, prices=climb(LAUNCH, 20 * LAUNCH, 200, hold=70), first_trader=0x20000)
    [runner] = (await _hunt(market)).runners
    assert not runner.is_new
    assert runner.multiple == pytest.approx(20, rel=0.2)
    assert accumulated[0] in {buy.wallet for buy in runner.early_buys}


async def test_a_token_nobody_can_sell_is_not_a_runner() -> None:
    market = _market()
    token = market.token("HONEY", born=DAY + HOUR)
    run_up(market, market.pool(token), token, start=DAY + 2 * HOUR, prices=climb(LAUNCH, 50 * LAUNCH, 900), sells=False, every=20)
    hunt = await _hunt(market)
    assert hunt.runners == []
    assert hunt.rejected == {token: "almost nobody managed to sell"}


async def test_a_handful_of_wallets_trading_together_is_not_a_runner() -> None:
    market = _market()
    token = market.token("WASH", born=DAY + HOUR)
    pool = market.pool(token)
    for i, price in enumerate(climb(LAUNCH, 50 * LAUNCH, 300)):
        trader = addr(0x500 + i % 4)
        market.buy(trader, pool, token, amount=0.05 / price, spend=0.05, block=DAY + 2 * HOUR + i * 60)
        market.sell(trader, pool, token, amount=0.05 / price, receive=0.05, block=DAY + 2 * HOUR + i * 60 + 1)
    hunt = await _hunt(market)
    assert hunt.runners == []
    assert hunt.rejected == {token: "only 4 distinct buyers"}


async def test_births_are_read_from_mints_when_the_node_forgot_old_state() -> None:
    market = _market(state_floor=3 * DAY - 200)
    born = DAY + 10 * HOUR
    token = market.token("INKU", born=born)
    run_up(market, market.pool(token), token, start=born + 30, prices=climb(LAUNCH, 40 * LAUNCH, 300))
    [runner] = (await _hunt(market)).runners
    assert runner.born_block == born


async def test_a_scan_of_a_past_period_ignores_what_came_after() -> None:
    market = _market()
    token = market.token("LATER", born=2 * DAY + 10 * HOUR)
    run_up(market, market.pool(token), token, start=2 * DAY + 10 * HOUR + 30, prices=climb(LAUNCH, 40 * LAUNCH, 200))
    rpc = market.rpc()
    hunt = await hunt_runners(rpc, BlockClock(rpc), SETTINGS, until=market.node.time_of(2 * DAY))
    assert hunt.runners == []
