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

Observations = dict[int, list[float]]
"""Window index -> prices seen in it, raw quote units per raw token unit."""


@dataclass(slots=True)
class PriceSeries:
    """Raw native units per raw token unit, over time."""

    times: list[int]
    prices: list[float]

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

    def usd(self, coins: float | None) -> float | None:
        return None if coins is None or self.usd_per_native is None else coins * self.usd_per_native


async def appraise(rpc: EvmRpc, tape: Tape, book: PoolBook, *, native_symbol: str | None = None) -> Money:
    prices: dict[str, Observations] = defaultdict(lambda: defaultdict(list))
    for index, window in enumerate(tape.windows):
        for swap in window.swaps:
            if swap.pool in book.pools and swap.price_1_per_0:
                prices[swap.pool][index].append(swap.price_1_per_0)

    degree: Counter[str] = Counter()
    activity: Counter[str] = Counter()
    for pool_id, seen in prices.items():
        for token in (book.pools[pool_id].token0, book.pools[pool_id].token1):
            degree[token] += 1
            activity[token] += sum(map(len, seen.values()))
    ranking = sorted((t for t in degree if t != ZERO_ADDRESS), key=lambda t: (degree[t], activity[t]), reverse=True)
    hubs = await describe_tokens(rpc, ranking[:_HUBS])

    wrapped = await _find_wrapped_coin(rpc, ranking[:_COIN_CANDIDATES], hubs)
    money = Money(wrapped=wrapped, native_symbol=native_symbol or _unwrapped_name(hubs, wrapped))
    dollars = [t for t in ranking[:_HUBS] if t != wrapped and _DOLLAR.search(hubs[t].symbol)]
    _price_everything(money, tape, book, prices, [*dollars, *(t for t in ranking if t != wrapped and t not in dollars)])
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


def _price_everything(
    money: Money, tape: Tape, book: PoolBook, prices: dict[str, Observations], tokens: list[str]
) -> None:
    """Coins first, then dollars, then the rest from the most connected down:
    by the time a token is reached, whatever it is quoted in has a price."""
    remaining = tokens
    while remaining:
        unpriced = []
        for token in remaining:
            series = _price_series(money, tape, token, [p for p in book.of_token(token) if p.id in prices], prices)
            if series is None:
                unpriced.append(token)
            else:
                money.series[token] = series
        if len(unpriced) == len(remaining):
            return
        remaining = unpriced


def _price_series(
    money: Money, tape: Tape, token: str, pools: Iterable[Pool], prices: dict[str, Observations]
) -> PriceSeries | None:
    busiest: dict[int, tuple[int, float]] = {}
    for pool in pools:
        quote = pool.other(token)
        for index, seen in prices[pool.id].items():
            quote_price = money.raw_price(quote, tape.windows[index].timestamp)
            if quote_price is None:
                break
            if len(seen) > busiest.get(index, (0, 0.0))[0]:
                spot = statistics.median(seen)
                busiest[index] = (len(seen), (spot if token == pool.token0 else 1 / spot) * quote_price)
    if not busiest:
        return None
    order = sorted(busiest)
    return PriceSeries([tape.windows[i].timestamp for i in order], [busiest[i][1] for i in order])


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
