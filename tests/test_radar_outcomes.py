"""What became of the tokens alerted? The only measure of whether alerts are any good."""
from __future__ import annotations

import itertools
from dataclasses import replace
from datetime import UTC, datetime

import pytest

from snipe_rugg.evm.blocks import BlockClock
from snipe_rugg.radar.desk import Kind
from snipe_rugg.radar.outcomes import FollowUp, measure, summarize
from snipe_rugg.radar.pools import Pool
from tests.evm_launches import DAY, HOUR, launch_market
from tests.evm_market import USDC, WETH, FakeMarket
from tests.evm_node import addr

START = 2 * DAY
PRICE = 1e-6


class Story:
    """A token alerted at block START, and what its price did next."""

    def __init__(self, quote: str = WETH) -> None:
        self.market: FakeMarket = launch_market()
        self.token = self.market.token("COIN", born=START - HOUR)
        self.pool = self.market.pool(self.token, quote)
        self.quote = quote
        self._trader = 0x3000
        token0, token1, _ = self.market.pools[self.pool]
        scale = 1.0 if quote == WETH else 1e-12
        self.follow_up = FollowUp(
            pool=Pool(self.pool, self.pool, token0, token1),
            token=self.token,
            price=PRICE * scale,
            started=self.market.node.time_of(START),
            measured_block=START,
        )

    def trades(self, factor: float, *, after: int, count: int = 6) -> None:
        for i in range(count):
            self._trader += 1
            self.market.buy(
                addr(self._trader), self.pool, self.token, amount=0.1 / (factor * PRICE), spend=0.1, block=START + after + i
            )

    async def at(self, seconds: int) -> FollowUp:
        self.market.node.head = START + seconds
        rpc = self.market.rpc()
        self.follow_up = await measure(rpc, BlockClock(rpc), self.follow_up)
        return self.follow_up


@pytest.mark.parametrize("quote", [WETH, USDC])
async def test_the_price_is_noted_at_each_mark(quote: str) -> None:
    story = Story(quote)
    story.trades(2, after=600)
    story.trades(8, after=3000)
    story.trades(4, after=3 * HOUR)
    result = await story.at(4 * HOUR)
    assert result.marks == {"15m": pytest.approx(2, rel=0.01), "1h": pytest.approx(8, rel=0.01)}
    assert result.last == pytest.approx(4, rel=0.01)
    assert result.peak == pytest.approx(8, rel=0.01)
    assert not result.finished


async def test_measuring_little_by_little_gives_the_same() -> None:
    story = Story()
    story.trades(2, after=600)
    await story.at(1000)
    story.trades(8, after=3000)
    await story.at(3500)
    await story.at(3700)
    story.trades(4, after=3 * HOUR)
    result = await story.at(DAY + 60)
    assert result.marks == {
        "15m": pytest.approx(2, rel=0.01), "1h": pytest.approx(8, rel=0.01),
        "6h": pytest.approx(4, rel=0.01), "24h": pytest.approx(4, rel=0.01),
    }
    assert result.finished


async def test_once_the_liquidity_is_gone_it_is_worth_nothing() -> None:
    """Seen live on Robinhood: "x25" for a token whose pool had been emptied hours before."""
    story = Story()
    story.trades(8, after=600)
    await story.at(1800)
    story.market.withdraw(story.pool, block=START + 2 * HOUR)
    result = await story.at(7 * HOUR)
    assert result.marks == {"15m": pytest.approx(8, rel=0.01), "1h": pytest.approx(8, rel=0.01), "6h": 0.0}
    assert (result.last, result.withdrawn) == (0.0, True)
    assert result.peak == pytest.approx(8, rel=0.01)  # it could have been sold at that time
    [results] = summarize([(Kind.BUY, result)])
    assert (results.lost_half, results.withdrawn) == (1.0, 1.0)


async def test_one_absurd_trade_is_not_a_peak() -> None:
    story = Story()
    story.trades(2, after=600)
    story.trades(500, after=700, count=1)
    story.trades(2, after=800)
    assert (await story.at(HOUR)).peak == pytest.approx(2, rel=0.01)


async def test_a_token_nobody_trades_any_more_kept_its_price() -> None:
    result = await Story().at(DAY + 60)
    assert result.marks == {"15m": 1.0, "1h": 1.0, "6h": 1.0, "24h": 1.0}
    assert result.finished


_numbers = itertools.count(1)


def _done(kind: Kind, peak: float, day: float) -> tuple[Kind, FollowUp]:
    """Another token each time."""
    token = addr(next(_numbers))
    return kind, FollowUp(
        pool=Pool("0x1", "0x1", token, "0x3"), token=token, price=1.0, started=0, measured_block=0, peak=peak, last=day, marks={"1h": 1.5, "24h": day}
    )


def test_the_summary_tells_typical_results_not_only_the_best() -> None:
    rows = summarize(
        [_done(Kind.BUY, 1.2, 0.5), _done(Kind.BUY, 9.0, 3.0), _done(Kind.BUY, 1.0, 0.1), _done(Kind.CONVERGENCE, 4.0, 2.0)]
    )
    by_kind = {row.kind: row for row in rows}
    buys = by_kind[Kind.BUY]
    assert buys.tokens == 3
    assert buys.median["24h"] == 0.5
    assert buys.best == 1.2
    assert buys.reached == {2: pytest.approx(1 / 3), 5: pytest.approx(1 / 3)}
    assert buys.lost_half == pytest.approx(2 / 3)
    assert by_kind[Kind.CONVERGENCE].tokens == 1
    assert by_kind[Kind.CONVERGENCE].reached == {2: 1.0, 5: 0.0}


def test_a_token_told_about_several_times_is_one_result() -> None:
    """Ten people buying the same runner is one good find, not ten."""
    first, again = _done(Kind.BUY, 8.0, 4.0), _done(Kind.BUY, 2.0, 1.0)
    again = (Kind.BUY, replace(again[1], token=first[1].token))
    [row] = summarize([first, again, _done(Kind.BUY, 1.0, 0.1)])
    assert row.tokens == 2
    assert row.best == 4.5  # of 8 and 1: what followed the first alert


def test_follow_ups_know_when_they_are_finished() -> None:
    _, done = _done(Kind.BUY, 1, 1)
    assert done.finished
    assert datetime.fromtimestamp(done.started, UTC).year == 1970
