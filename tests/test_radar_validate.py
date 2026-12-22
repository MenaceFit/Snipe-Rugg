"""Is following these wallets worth anything? Chosen on one period, judged on the next."""
from __future__ import annotations

from dataclasses import replace

import pytest

from snipe_rugg.evm.blocks import BlockClock
from snipe_rugg.radar.desk import Kind
from snipe_rugg.radar.validate import Validation, validate
from tests.evm_launches import DAY, HOUR, SETTINGS, Launch, launch_market
from tests.evm_market import FakeMarket
from tests.evm_node import addr

SHARP, TWIN = addr(0x5A), addr(0x5B)
LUCKY = [addr(0x1C00 + i) for i in range(8)]
CUT = 2 * DAY
QUICK = replace(SETTINGS, lookback_days=1)
"""The market is three days old: judged on the last one, chosen on the one before."""


def _past(market: FakeMarket) -> None:
    """Three runners that SHARP found every time, and everybody else once."""
    for number in range(3):
        launch = Launch(market, number)
        launch.sell(SHARP, launch.buy(SHARP, minute=5), minute=180)
        for i, wallet in enumerate(LUCKY):
            if i % 3 == number:
                launch.buy(wallet, minute=20 + i)


class Next:
    """A token of the period that follows: bought at some price, traded at others."""

    def __init__(self, market: FakeMarket, number: int, *factors: float) -> None:
        self.market = market
        self.born = CUT + HOUR + number * HOUR
        self.token = market.token(f"NEXT{number}", born=self.born)
        self.pool = market.pool(self.token)
        self.trader = 0x900000 + number * 0x1000
        self.trades(1.0, at=60)
        for i, factor in enumerate(factors):
            self.trades(factor, at=1800 + i * 1800)

    def trades(self, factor: float, *, at: int, count: int = 6) -> None:
        for i in range(count):
            self.trader += 1
            self.market.buy(
                addr(self.trader), self.pool, self.token, amount=0.1 / (factor * 1e-6), spend=0.1, block=self.born + at + i
            )

    def buy(self, wallet: str, *, price: float = 1.0, at: int = 300) -> None:
        self.market.buy(wallet, self.pool, self.token, amount=0.2 / (price * 1e-6), spend=0.2, block=self.born + at)


async def _validate(market: FakeMarket, **options: int) -> Validation:
    rpc = market.rpc()
    return await validate(rpc, BlockClock(rpc), QUICK, hours=24, against=1000, **options)


async def test_wallets_are_judged_on_what_they_bought_afterwards() -> None:
    market = launch_market()
    _past(market)
    for number in range(4):
        Next(market, number, 4, 8, 6).buy(SHARP)
        Next(market, 10 + number, 0.5, 0.3).buy(LUCKY[number])
    result = await _validate(market, count=1)
    assert result.chosen.wallets == [SHARP]
    assert set(result.others.wallets) >= set(LUCKY[:4])
    assert SHARP not in result.others.wallets
    [chosen], [others] = result.chosen.results, result.others.results
    assert (chosen.kind, chosen.tokens, chosen.reached) == (Kind.BUY, 4, {2: 1.0, 5: 1.0})
    assert chosen.median["1h"] == pytest.approx(8, rel=0.05)
    assert (others.tokens, others.reached) == (4, {2: 0.0, 5: 0.0})
    assert others.lost_half == 1.0


async def test_the_price_is_the_one_a_follower_would_have_paid() -> None:
    """The wallet buys, its followers rush in behind it: they don't get its price."""
    market = launch_market()
    _past(market)
    token = Next(market, 0, 4)
    token.buy(SHARP, at=300)
    token.trades(2, at=310)  # within the 30 seconds it takes to follow
    [chosen] = (await _validate(market, count=1)).chosen.results
    assert chosen.median["1h"] == pytest.approx(2, rel=0.05)


async def test_nothing_from_afterwards_helps_choosing() -> None:
    market = launch_market()
    _past(market)
    prophet = addr(0xBAD)
    for number in range(4):
        Next(market, number, 10, 40, 40).buy(prophet)
    result = await _validate(market, count=5)
    assert prophet not in result.chosen.wallets
    assert prophet not in result.others.wallets


async def test_two_wallets_of_one_person_are_one_choice() -> None:
    market = launch_market()
    for number in range(3):
        launch = Launch(market, number)
        for wallet in (SHARP, TWIN):  # the same second each time
            launch.sell(wallet, launch.buy(wallet, minute=5), minute=180)
        launch.buy(LUCKY[number], minute=20)
    token = Next(market, 0, 4)
    token.buy(SHARP)
    token.buy(TWIN)
    result = await _validate(market, count=1)
    assert set(result.chosen.wallets) == {SHARP, TWIN}
    assert not {SHARP, TWIN} & set(result.others.wallets)
    assert [r.kind for r in result.chosen.results] == [Kind.BUY]  # not two people agreeing


async def test_whether_it_could_be_luck() -> None:
    market = launch_market()
    _past(market)
    for number in range(8):
        Next(market, number, 1.1, 1.2).buy(LUCKY[number])
        Next(market, 10 + number, 1.1, 1.2).buy(SHARP)
    same = await _validate(market, count=1)
    assert same.luck is not None
    assert same.luck > 0.3  # no better than the others

    market = launch_market()
    _past(market)
    for number in range(8):
        Next(market, number, 0.7, 0.5).buy(LUCKY[number])
        Next(market, 10 + number, 6, 9).buy(SHARP)
    better = await _validate(market, count=1)
    assert better.luck is not None
    assert better.luck < 0.2  # one wallet among nine: it can't be proved much further


async def test_many_people_on_one_token_prove_as_much_as_one() -> None:
    """Seen live: fifty wallets of one operator, all in the same runner."""
    market = launch_market()
    for number in range(3):
        launch = Launch(market, number)
        for i, wallet in enumerate(LUCKY):
            launch.buy(wallet, minute=5 + i + number)
        launch.buy(SHARP, minute=40)
    runner = Next(market, 0, 6, 9)
    for i, wallet in enumerate(LUCKY):
        runner.buy(wallet, at=300 + 60 * i)
    result = await _validate(market, count=9)
    assert sum(r.tokens for r in result.chosen.results if r.kind is Kind.BUY) == 1


async def test_nothing_bought_since_proves_nothing() -> None:
    market = launch_market()
    _past(market)
    result = await _validate(market, count=1)
    assert result.luck is None
    assert result.chosen.results == []


async def test_no_runner_to_choose_wallets_on() -> None:
    result = await _validate(launch_market())
    assert result.chosen.wallets == result.others.wallets == []
    assert result.luck is None


async def test_a_token_whose_price_cannot_be_followed_is_counted_apart() -> None:
    market = launch_market()
    _past(market)
    token = Next(market, 0, 4)
    token.buy(SHARP, at=23 * HOUR - 65)  # nobody had the time to follow
    result = await _validate(market, count=1)
    assert result.chosen.results == []
    assert result.unmeasured == 1
