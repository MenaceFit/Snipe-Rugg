"""What any token of a chain is worth in that chain's own coin, from its pools.

Nothing about the chain is known in advance. The wrapped native coin is the
token whose contract holds as many native coins as it has issued; dollar tokens
are the ones named like it, that barely move against the coin, *and* agree with
each other on its price; everything else is priced through the pools linking it
to those.
"""
from __future__ import annotations

import bisect
import re
import statistics
from collections import Counter, defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field

from snipe_rugg.evm.abi import ZERO_ADDRESS
from snipe_rugg.evm.decode import Swap
from snipe_rugg.evm.rpc import EvmRpc
from snipe_rugg.evm.tokens import TokenInfo, describe_tokens
from snipe_rugg.radar.pools import Pool, PoolBook
from snipe_rugg.radar.tape import Tape

ONE_COIN = 10**18
_HUBS = 40
_COIN_CANDIDATES = 12
_DOLLAR = re.compile(r"USD|^X?DAI$|^GHO$|^HONEY$|^FRAX$", re.IGNORECASE)
_DOLLAR_TOLERANCE = 0.05
_DOLLAR_MAX_SWING = 1.5
"""Highest over lowest price against the coin in a few days. Coins do move, never that much more."""

_MARGINAL_POOL = 0.05
"""Pools with less than this share of a token's trading don't get to price it."""

Trades = dict[int, list[Swap]]
"""Window index -> swaps of one pool seen in it."""


@dataclass(slots=True)
class PriceSeries:
    """Raw native units per raw token unit, over time."""

    times: list[int]
    prices: list[float]
    coins: list[float] = field(default_factory=list)
    """Traded in each of those samples, all pools together, in native coins."""
    traded: float = field(init=False)

    def __post_init__(self) -> None:
        self.traded = sum(self.coins)

    def traded_since(self, timestamp: int) -> float:
        return sum(coins for time, coins in zip(self.times, self.coins, strict=False) if time >= timestamp)

    @property
    def swing(self) -> float:
        return max(self.prices) / min(self.prices)

    def at(self, timestamp: int) -> float:
        """The nearest observation in time."""
        index = bisect.bisect_left(self.times, timestamp)
        if index == 0:
            return self.prices[0]
        if index == len(self.times):
            return self.prices[-1]
        before = timestamp - self.times[index - 1] <= self.times[index] - timestamp
        return self.prices[index - 1 if before else index]


@dataclass(slots=True)
class Money:
    wrapped: str | None
    native_symbol: str
    usd_per_native: float | None = None
    stables: frozenset[str] = frozenset()
    series: dict[str, PriceSeries] = field(default_factory=dict)
    seen: float = 1.0
    """Share of the period's trading the prices come from."""

    def is_native(self, token: str) -> bool:
        return token == ZERO_ADDRESS or token == self.wrapped

    def is_money(self, token: str) -> bool:
        """Something people pay with, never a token they speculate on."""
        return self.is_native(token) or token in self.stables

    def raw_price(self, token: str, timestamp: int) -> float | None:
        """Raw native units per raw unit of `token`."""
        if self.is_native(token):
            return 1.0
        series = self.series.get(token)
        return series.at(timestamp) if series else None

    def value(self, token: str, amount: float, timestamp: int) -> float | None:
        """What `amount` raw units were worth, in whole native coins."""
        price = self.raw_price(token, timestamp)
        return None if price is None else amount * price / ONE_COIN

    def support(self, token: str) -> float:
        """Estimated trading of a token over the period, in native coins: how much
        its price is worth believing."""
        series = self.series.get(token)
        return series.traded / self.seen if series else 0.0

    def paid(self, token: str, amount: float, timestamp: int) -> float | None:
        """What a payment of `amount` raw units of `token` amounts to, in native
        coins. None when it would be more than all of that token's own trading:
        a single dust trade can give any worthless token any price."""
        coins = self.value(token, amount, timestamp)
        if coins is None or self.is_money(token) or coins <= self.support(token):
            return coins
        return None

    def usd(self, coins: float | None) -> float | None:
        return None if coins is None or self.usd_per_native is None else coins * self.usd_per_native


async def appraise(rpc: EvmRpc, tape: Tape, book: PoolBook, *, native_symbol: str | None = None) -> Money:
    trades: dict[str, Trades] = defaultdict(lambda: defaultdict(list))
    for index, window in enumerate(tape.windows):
        for swap in window.swaps:
            if swap.pool in book.pools and swap.price_1_per_0:
                trades[swap.pool][index].append(swap)

    degree: Counter[str] = Counter()
    activity: Counter[str] = Counter()
    for pool_id, seen in trades.items():
        for token in (book.pools[pool_id].token0, book.pools[pool_id].token1):
            degree[token] += 1
            activity[token] += sum(map(len, seen.values()))
    ranking = sorted((t for t in degree if t != ZERO_ADDRESS), key=lambda t: (degree[t], activity[t]), reverse=True)
    hubs = await describe_tokens(rpc, ranking[:_HUBS])

    wrapped = await _find_wrapped_coin(rpc, ranking[:_COIN_CANDIDATES], hubs)
    money = Money(
        wrapped=wrapped, native_symbol=native_symbol or _unwrapped_name(hubs, wrapped), seen=max(tape.coverage, 1e-6)
    )
    dollars = [t for t in ranking[:_HUBS] if t != wrapped and _DOLLAR.search(hubs[t].symbol)]
    _price_everything(money, tape, book, trades, [*dollars, *(t for t in ranking if t != wrapped and t not in dollars)])
    _settle_on_dollar(money, dollars, hubs, activity)
    return money


async def _find_wrapped_coin(rpc: EvmRpc, candidates: list[str], hubs: dict[str, TokenInfo]) -> str | None:
    balances = await rpc.batch([("eth_getBalance", [token, "latest"]) for token in candidates])
    for token, balance in zip(candidates, balances, strict=True):
        supply = hubs[token].supply
        if balance and supply > 0 and int(balance, 16) >= 0.9 * supply:
            return token
    return None


def _unwrapped_name(hubs: dict[str, TokenInfo], wrapped: str | None) -> str:
    symbol = hubs[wrapped].symbol if wrapped else "COIN"
    return symbol[1:] if len(symbol) > 2 and symbol[0] in "wW" else symbol


def _price_everything(money: Money, tape: Tape, book: PoolBook, trades: dict[str, Trades], tokens: list[str]) -> None:
    """Coins first, then dollars, then the rest from the most connected down:
    by the time a token is reached, whatever it is quoted in has a price."""
    remaining = tokens
    while remaining:
        unpriced = []
        for token in remaining:
            series = _price_series(money, tape, token, [p for p in book.of_token(token) if p.id in trades], trades)
            if series is None:
                unpriced.append(token)
            else:
                money.series[token] = series
        if len(unpriced) == len(remaining):
            return
        remaining = unpriced


def _price_series(
    money: Money, tape: Tape, token: str, pools: Iterable[Pool], trades: dict[str, Trades]
) -> PriceSeries | None:
    """The price in each window comes from the pool where most money traded in it."""
    seen: dict[str, dict[int, list[tuple[float, float]]]] = {}  # pool -> window -> (price, coins traded)
    volumes: dict[str, float] = {}
    for pool in pools:
        quote, is_first = pool.other(token), token == pool.token0
        if money.raw_price(quote, 0) is None:
            continue
        by_window = {
            index: points
            for index, swaps in trades[pool.id].items()
            if (points := _priced(money, swaps, quote, is_first, tape.windows[index].timestamp))
        }
        if by_window:
            seen[pool.id] = by_window
            volume = sum(coins for points in by_window.values() for _, coins in points)
            volumes[pool.id] = volume if money.is_native(quote) else min(volume, money.support(quote))
    total = sum(volumes.values())
    if not total:
        return None
    best: dict[int, tuple[float, float]] = {}  # window -> (coins traded, price)
    traded: dict[int, float] = defaultdict(float)
    for pool_id, windows in seen.items():
        if volumes[pool_id] < _MARGINAL_POOL * total:
            continue
        credit = volumes[pool_id] / sum(coins for points in windows.values() for _, coins in points)
        for index, points in windows.items():
            coins = credit * sum(weight for _, weight in points)
            traded[index] += coins
            if coins > best.get(index, (0.0, 0.0))[0]:
                best[index] = (coins, _weighted_median(points))
    order = sorted(best)
    if not order:
        return None
    return PriceSeries(
        times=[tape.windows[i].timestamp for i in order],
        prices=[best[i][1] for i in order],
        coins=[traded[i] for i in order],
    )


def _priced(
    money: Money, swaps: Iterable[Swap], quote: str, is_first: bool, timestamp: int
) -> list[tuple[float, float]]:
    """(price, coins traded) of each swap whose payment can be valued."""
    quote_price = money.raw_price(quote, timestamp) or 0.0
    points = []
    for swap in swaps:
        spot = swap.price_1_per_0 or 0.0
        coins = money.paid(quote, abs(swap.amount1 if is_first else swap.amount0), timestamp)
        if coins:
            points.append(((spot if is_first else 1 / spot) * quote_price, coins))
    return points


def _weighted_median(points: list[tuple[float, float]]) -> float:
    half = sum(weight for _, weight in points) / 2
    running = 0.0
    for value, weight in sorted(points):
        running += weight
        if running >= half:
            return value
    return points[-1][0]


def _settle_on_dollar(money: Money, dollars: list[str], hubs: dict[str, TokenInfo], activity: Counter[str]) -> None:
    """The price most trading agrees on; a token merely named like a dollar gives
    itself away by disagreeing with the others."""
    quotes = {
        token: ONE_COIN / (statistics.median(money.series[token].prices) * 10 ** hubs[token].decimals)
        for token in dollars
        if token in money.series and money.series[token].swing <= _DOLLAR_MAX_SWING
    }
    if not quotes:
        return

    def agreeing_with(reference: float) -> dict[str, float]:
        return {t: usd for t, usd in quotes.items() if abs(usd / reference - 1) <= _DOLLAR_TOLERANCE}

    agreeing = max(map(agreeing_with, quotes.values()), key=lambda group: sum(activity[t] for t in group))
    money.usd_per_native = statistics.median(agreeing.values())
    money.stables = frozenset(agreeing)
