"""What did the price do after an alert? Alerts nobody checks are worth nothing.

The price is followed in the pool the token traded in at the time of the alert,
against the price of that moment: what somebody acting on the alert could have
paid, not what the followed wallet paid. The peak needs several trades agreeing
on it. Once its liquidity was withdrawn, a token is worth nothing.
"""
from __future__ import annotations

import math
import statistics
from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace

from snipe_rugg.evm.blocks import BlockClock
from snipe_rugg.evm.decode import Swap
from snipe_rugg.evm.rpc import BlockHeader, EvmRpc
from snipe_rugg.radar.desk import Kind
from snipe_rugg.radar.early import swaps_of
from snipe_rugg.radar.liquidity import when_withdrawn
from snipe_rugg.radar.pools import Pool

MARKS: dict[str, int] = {"15m": 900, "1h": 3600, "6h": 6 * 3600, "24h": 24 * 3600}
_FACTORS = (2, 5)
_AGREEING = 5
_BEFORE = 3600
"""Seconds before an alert in which its token was surely traded."""
_LAST_MARK = max(MARKS, key=MARKS.__getitem__)


@dataclass(slots=True, frozen=True)
class FollowUp:
    pool: Pool
    token: str
    price: float
    """Raw units of the pool's other token per raw unit of this one, at the alert."""
    started: int
    measured_block: int
    last: float = 1.0
    """Latest price over the alert's."""
    peak: float = 1.0
    marks: dict[str, float] = field(default_factory=dict)

    @property
    def finished(self) -> bool:
        return _LAST_MARK in self.marks

    @property
    def withdrawn(self) -> bool:
        """Its liquidity left: no trade leads to a price of exactly nothing."""
        return self.last == 0


def begin(token: str, pools: Mapping[str, Pool], swaps: Iterable[Swap], *, started: int, block: int) -> FollowUp | None:
    """From the latest price in the pool these swaps used most; None if they never traded the token."""
    traded: dict[str, int] = defaultdict(int)
    latest: dict[str, float] = {}
    for swap in swaps:
        pool = pools.get(swap.pool)
        price = pool and _price_of(token, pool, swap)
        if pool and price:
            traded[pool.id] += abs(swap.amount0 if pool.token0 == token else swap.amount1)
            latest[pool.id] = price
    if not traded:
        return None
    busiest = pools[max(traded, key=traded.__getitem__)]
    return FollowUp(busiest, token, latest[busiest.id], started=started, measured_block=block)


def _price_of(token: str, pool: Pool, swap: Swap) -> float | None:
    spot = swap.price_1_per_0
    return (spot if token == pool.token0 else 1 / spot) if spot else None


async def measure(rpc: EvmRpc, clock: BlockClock, follow_up: FollowUp) -> FollowUp:
    head = await clock.head()
    if head.number <= follow_up.measured_block:
        return follow_up
    spacing = await clock.seconds_per_block()
    pool = follow_up.pool
    swaps = await swaps_of(rpc, [pool], follow_up.measured_block + 1, head.number)
    gone = None
    if not follow_up.withdrawn or swaps:
        # The trade before a withdrawal may be older than the last measure.
        before = max(1, head.number - math.ceil((head.timestamp - follow_up.started + _BEFORE) / spacing))
        trades = swaps or await swaps_of(rpc, [pool], before, follow_up.measured_block)
        gone = await when_withdrawn(rpc, follow_up.token, pool, trades[-1], head.number) if trades else None

    def time_of(block: int) -> int:
        return head.timestamp - round((head.number - block) * spacing)

    return carry_on(follow_up, swaps, head, time_of, gone=gone)


def carry_on(
    follow_up: FollowUp, swaps: Iterable[Swap], now: BlockHeader, time_of: Callable[[int], int], *, gone: int | None = None
) -> FollowUp:
    """`swaps`: everything its pool traded from the last measure until `now`; `gone`:
    the block its liquidity left in, after them."""
    path = [
        (swap.timestamp or time_of(swap.block), price / follow_up.price)
        for swap in swaps
        if (price := _price_of(follow_up.token, follow_up.pool, swap))
    ]
    peak = max(follow_up.peak, _sustained([ratio for _, ratio in path]))
    if gone is not None:
        path.append((time_of(gone), 0.0))
    marks = dict(follow_up.marks)
    for name, delay in MARKS.items():
        due = follow_up.started + delay
        if name not in marks and now.timestamp >= due:
            marks[name] = next((ratio for at, ratio in reversed(path) if at <= due), follow_up.last)
    return replace(
        follow_up,
        measured_block=now.number,
        last=path[-1][1] if path else follow_up.last,
        peak=peak,
        marks=marks,
    )


def _sustained(ratios: Sequence[float]) -> float:
    """The highest price several trades in a row agreed on."""
    if len(ratios) < _AGREEING:
        return statistics.median(ratios) if ratios else 0.0
    return max(statistics.median(ratios[i : i + _AGREEING]) for i in range(len(ratios) - _AGREEING + 1))


@dataclass(slots=True, frozen=True)
class Results:
    kind: Kind | None
    """None: alerts of every kind."""
    tokens: int
    median: dict[str, float]
    """Typical price at each mark, over the alert's."""
    best: float
    """Typical highest price reached, over the alert's."""
    reached: dict[int, float]
    """Share of the alerts whose price was at some point multiplied by 2, by 5."""
    lost_half: float
    """Share whose latest price is at most half of the alert's."""
    withdrawn: float = 0.0
    """Share whose liquidity left: these count as lost too."""


def once_per_token(follow_ups: Iterable[FollowUp]) -> list[FollowUp]:
    """From the first alert about each: ten people on one runner are one good find, not ten."""
    first: dict[str, FollowUp] = {}
    for follow_up in follow_ups:
        first.setdefault(follow_up.token, follow_up)
    return list(first.values())


def results_of(kind: Kind | None, alerts: Iterable[FollowUp]) -> Results:
    follow_ups = once_per_token(alerts)
    share = 1 / len(follow_ups)
    seen = {name: [f.marks[name] for f in follow_ups if name in f.marks] for name in MARKS}
    return Results(
        kind=kind,
        tokens=len(follow_ups),
        median={name: statistics.median(ratios) for name, ratios in seen.items() if ratios},
        best=statistics.median(f.peak for f in follow_ups),
        reached={factor: share * sum(f.peak >= factor for f in follow_ups) for factor in _FACTORS},
        lost_half=share * sum(f.last <= 0.5 for f in follow_ups),
        withdrawn=share * sum(f.withdrawn for f in follow_ups),
    )


def summarize(follow_ups: Iterable[tuple[Kind, FollowUp]]) -> list[Results]:
    by_kind: dict[Kind, list[FollowUp]] = defaultdict(list)
    for kind, follow_up in follow_ups:
        by_kind[kind].append(follow_up)
    return [results_of(kind, found) for kind, found in by_kind.items()]
