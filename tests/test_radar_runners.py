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


async def test_a_price_that_climbed_on_almost_no_trading_is_not_a_runner() -> None:
    market = _market()
    token = market.token("THIN", born=DAY + HOUR, supply=1e13)
    prices = climb(LAUNCH, 200 * LAUNCH, 900)
    run_up(market, market.pool(token), token, start=DAY + 2 * HOUR, prices=prices, every=20, spend=0.01)
    hunt = await _hunt(market)
    assert hunt.runners == []
    assert hunt.rejected == {token: "its price climbed on almost no trading"}


async def test_the_creator_is_known_even_when_the_take_off_came_days_later() -> None:
    market = _market()
    creator = addr(0xDE)
    token = market.token("PATIENT", born=DAY + HOUR, creator=creator)
    pool = market.pool(token)
    run_up(market, pool, token, start=DAY + 2 * HOUR, prices=[LAUNCH] * 60, every=1200)
    run_up(market, pool, token, start=2 * DAY + 10 * HOUR, prices=climb(LAUNCH, 20 * LAUNCH, 200, hold=70), first_trader=0x20000)
    [runner] = (await _hunt(market)).runners
    assert runner.trading.from_block > DAY + HOUR
    assert runner.creator == creator


async def test_progress_is_reported() -> None:
    steps: list[str] = []
    rpc = _market().rpc()
    await hunt_runners(rpc, BlockClock(rpc), SETTINGS, report=steps.append)
    assert len(steps) >= 3


async def test_births_are_read_from_mints_when_the_node_forgot_old_state() -> None:
    market = _market(state_floor=3 * DAY - 200, max_span=500)
    creator, born = addr(0xDE), DAY + 10 * HOUR
    token = market.token("INKU", born=born, creator=creator)
    old = market.token("SLEEPY", born=50)
    run_up(market, market.pool(token), token, start=born + 30, prices=climb(LAUNCH, 40 * LAUNCH, 300))
    run_up(market, market.pool(old), old, start=2 * DAY, prices=climb(LAUNCH, 40 * LAUNCH, 300), first_trader=0x20000)
    runners = {r.token.symbol: r for r in (await _hunt(market)).runners}
    assert (runners["INKU"].is_new, runners["INKU"].born_block, runners["INKU"].creator) == (True, born, creator)
    assert (runners["SLEEPY"].is_new, runners["SLEEPY"].born_block) == (False, None)


async def test_dating_the_tokens_costs_little_whatever_the_node() -> None:
    """Only the few tokens worth reading need an exact birth."""
    for options, method, most in (({}, "eth_getCode", 120), ({"state_floor": 3 * DAY - 200, "max_span": 500}, "eth_getLogs", 400)):
        market = _market(**options)
        for i in range(60):
            token = market.token(f"T{i}", born=DAY + i * 1800)
            run_up(market, market.pool(token), token, start=DAY + i * 1800 + 9, prices=[LAUNCH] * 80, first_trader=0x20000 + i * 100)
        hunt = await _hunt(market, RadarSettings(lookback_days=2, samples=48, min_buyers=10, min_volume_usd=0, max_candidates=4))
        assert hunt.tokens_seen == 60
        assert market.node.count(method) < most


async def test_the_first_trades_on_a_launch_curve_count_even_if_the_pool_came_much_later() -> None:
    market = _market()
    born, curve = DAY + 6 * HOUR, addr(0xCC)
    token = market.token("CURVED", born=born)
    for i in range(20):
        buyer = addr(0x30000 + i)
        tx = market.transfer(token, curve, buyer, amount=0.05 / LAUNCH, block=born + 60 + i * 600)
        market.node.seal_receipt(tx, sender=buyer, to=curve, value=5 * 10**16)
    run_up(market, market.pool(token), token, start=born + 5 * HOUR, prices=climb(5 * LAUNCH, 40 * LAUNCH, 300, hold=70))
    [runner] = (await _hunt(market)).runners
    assert addr(0x30000) in {buy.wallet for buy in runner.early_buys}
    assert runner.multiple == pytest.approx(40, rel=0.15)


async def test_the_real_peak_is_found_between_the_samples() -> None:
    market = _market(max_span=600)  # ten minutes of every hour
    token = market.token("SPIKE", born=DAY + 14 * HOUR)
    pool = market.pool(token)
    peak = DAY + round(20.5 * 2 * DAY / 47) + 300  # halfway between two samples
    run_up(market, pool, token, start=peak - 6 * HOUR, prices=climb(LAUNCH, 20 * LAUNCH, 180))
    run_up(market, pool, token, start=peak - 3 * HOUR, prices=[20 * LAUNCH] * 130, first_trader=0x20000)
    spike = climb(20 * LAUNCH, 80 * LAUNCH, 45)
    run_up(market, pool, token, start=peak - 45 * 60, prices=[*spike, *reversed(spike)], first_trader=0x30000)
    run_up(market, pool, token, start=peak + 46 * 60, prices=[8 * LAUNCH] * 200, first_trader=0x40000)
    [runner] = (await _hunt(market)).runners
    assert runner.multiple == pytest.approx(80, rel=0.15)
    assert runner.peak_time == pytest.approx(market.node.time_of(peak), abs=600)


async def test_a_scan_of_a_past_period_ignores_what_came_after() -> None:
    market = _market()
    token = market.token("LATER", born=2 * DAY + 10 * HOUR)
    run_up(market, market.pool(token), token, start=2 * DAY + 10 * HOUR + 30, prices=climb(LAUNCH, 40 * LAUNCH, 200))
    rpc = market.rpc()
    hunt = await hunt_runners(rpc, BlockClock(rpc), SETTINGS, until=market.node.time_of(2 * DAY))
    assert hunt.runners == []


async def test_a_token_whose_liquidity_was_withdrawn_is_told_apart() -> None:
    market = _market()
    born = DAY + 10 * HOUR
    token = market.token("BIRCAT", born=born)
    pool = market.pool(token, kind="v4")
    buyers = run_up(market, pool, token, start=born + 30, prices=climb(LAUNCH, 40 * LAUNCH, 300, hold=70))
    market.withdraw(pool, block=born + 10 * HOUR)
    hunt = await _hunt(market)
    assert hunt.runners == []
    [gone] = hunt.withdrawn
    assert (gone.token.symbol, gone.withdrawn_time) == ("BIRCAT", market.node.time_of(born + 10 * HOUR))
    assert gone.now_vs_peak == 0
    assert gone.early_buys[0].wallet == buyers[0]
