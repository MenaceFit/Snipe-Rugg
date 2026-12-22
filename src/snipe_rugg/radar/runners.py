"""Finding the tokens that took off on a chain, from the chain itself.

The tape (tape.py) shows which prices climbed and which tokens are new; each
promising token is then read in full around its take-off, which gives its real
starting price, its first buyers, and the evidence that it was a real market:
enough different buyers, and people who managed to sell.
"""
from __future__ import annotations

import asyncio
import logging
import statistics
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field

from snipe_rugg.evm.abi import TOPIC_TRANSFER, ZERO_ADDRESS, topic_from_address
from snipe_rugg.evm.blocks import BlockClock
from snipe_rugg.evm.decode import parse_transfers
from snipe_rugg.evm.history import find_births
from snipe_rugg.evm.rpc import EvmRpc, EvmRpcError, NoUsableEndpoint
from snipe_rugg.evm.tokens import TokenInfo, describe_tokens
from snipe_rugg.radar.early import Buy, EarlyTrading, creator_of, read_early_trading
from snipe_rugg.radar.money import ONE_COIN, Money, appraise
from snipe_rugg.radar.pools import Pool, PoolBook
from snipe_rugg.radar.settings import RadarSettings
from snipe_rugg.radar.tape import DAY, Tape, record_tape

logger = logging.getLogger(__name__)

__all__ = ["Hunt", "RadarSettings", "Runner", "hunt_runners"]

_MIN_SWAPS_SEEN = 5
_RISING_ON_TAPE = 2.0
_MAX_MINT_CALLS = 400
_MIN_SELLERS = 3
_MIN_SELLER_SHARE = 0.05


@dataclass(slots=True)
class Runner:
    token: TokenInfo
    pools: list[Pool]
    is_new: bool
    """Created during the period scanned, as opposed to an old token waking up."""
    born_block: int | None
    born_time: int | None
    creator: str | None
    start_price: float
    peak_price: float
    peak_time: int
    last_price: float
    last_time: int
    trading: EarlyTrading
    early_buys: list[Buy]

    @property
    def multiple(self) -> float:
        return self.peak_price / self.start_price

    @property
    def now_vs_peak(self) -> float:
        return self.last_price / self.peak_price

    @property
    def peak_value(self) -> float:
        """The whole supply at the peak price, in native coins."""
        return self.token.supply * self.peak_price / ONE_COIN


@dataclass(slots=True)
class Hunt:
    """What a scan of one chain found, and what it looked at to find it."""

    tape: Tape
    money: Money
    book: PoolBook
    tokens_seen: int = 0
    new_tokens: int = 0
    runners: list[Runner] = field(default_factory=list)
    rejected: dict[str, str] = field(default_factory=dict)
    """Tokens whose price took off but that aren't real runners, and why."""


@dataclass(slots=True)
class _Candidate:
    info: TokenInfo
    path: list[tuple[int, float]]
    """(window index, price), as sampled."""
    is_new: bool
    born_block: int | None

    @property
    def peak(self) -> tuple[int, float]:
        return max(self.path, key=lambda point: point[1])

    @property
    def low_before_peak(self) -> float:
        peak_index = self.peak[0]
        return min(price for index, price in self.path if index <= peak_index)

    @property
    def multiple(self) -> float:
        return self.peak[1] / self.low_before_peak


async def hunt_runners(
    rpc: EvmRpc,
    clock: BlockClock,
    settings: RadarSettings | None = None,
    *,
    until: int | None = None,
    native_symbol: str | None = None,
) -> Hunt:
    settings = settings or RadarSettings()
    tape = await record_tape(
        rpc, clock, lookback=settings.lookback_days * DAY, samples=settings.samples, until=until
    )
    book = PoolBook(rpc)
    await book.learn_from_swaps(swap for window in tape.windows for swap in window.swaps)
    money = await appraise(rpc, tape, book, native_symbol=native_symbol)
    hunt = Hunt(tape, money, book)

    candidates = await _candidates(rpc, hunt)
    gate = asyncio.Semaphore(4)

    async def investigate(candidate: _Candidate) -> Runner | None:
        async with gate:
            try:
                return await _investigate(rpc, hunt, candidate, settings)
            except EvmRpcError as exc:
                hunt.rejected[candidate.info.address] = f"could not be read in full: {exc}"
                return None

    found = await asyncio.gather(*(investigate(c) for c in candidates[: settings.max_candidates]))
    runners = sorted((r for r in found if r), key=lambda r: r.multiple, reverse=True)
    hunt.runners = runners[: settings.max_runners]
    return hunt


# -- which tokens deserve a closer look ------------------------------------------------


async def _candidates(rpc: EvmRpc, hunt: Hunt) -> list[_Candidate]:
    seen = _swaps_per_token(hunt)
    tokens = [t for t, swaps in seen.items() if swaps >= _MIN_SWAPS_SEEN and t in hunt.money.series and not hunt.money.is_money(t)]
    hunt.tokens_seen = len(tokens)
    infos = await describe_tokens(rpc, tokens)
    paths = {t: _path(hunt, t) for t in tokens}
    births = await _births(rpc, hunt.tape, {t: hunt.tape.windows[paths[t][0][0]].to_block for t in tokens})
    candidates = [_Candidate(infos[t], paths[t], births.get(t) is not None, births.get(t)) for t in tokens]
    new = [c for c in candidates if c.is_new]
    hunt.new_tokens = len(new)

    # A new token already high in its first sample only shows its climb in its own
    # first trades. On one chain most launches start from about the same valuation,
    # so being worth many times the usual is what makes such a token worth reading.
    usual = statistics.quantiles([_value(c.info, c.path[0][1]) for c in new], n=4)[0] if len(new) > 3 else 0.0

    def promise(c: _Candidate) -> float:
        above_usual = _value(c.info, c.peak[1]) / usual if c.is_new and usual > 0 else 1.0
        return max(c.multiple, above_usual)

    promising = [c for c in candidates if c.is_new or c.multiple >= _RISING_ON_TAPE]
    return sorted(promising, key=lambda c: (c.multiple >= _RISING_ON_TAPE, promise(c)), reverse=True)


def _swaps_per_token(hunt: Hunt) -> Counter[str]:
    counts: Counter[str] = Counter()
    for window in hunt.tape.windows:
        for swap in window.swaps:
            pool = hunt.book.pools.get(swap.pool)
            if pool:
                counts[pool.token0] += 1
                counts[pool.token1] += 1
    return counts


def _path(hunt: Hunt, token: str) -> list[tuple[int, float]]:
    index_of = {window.timestamp: i for i, window in enumerate(hunt.tape.windows)}
    series = hunt.money.series[token]
    return [(index_of[t], price) for t, price in zip(series.times, series.prices, strict=True)]


def _value(token: TokenInfo, price: float) -> float:
    return token.supply * price / ONE_COIN


async def _births(rpc: EvmRpc, tape: Tape, alive_at: dict[str, int]) -> dict[str, int | None]:
    """Creation blocks of the tokens born during the period; None for older ones."""
    try:
        return await find_births(rpc, alive_at, after=tape.start.number)
    except NoUsableEndpoint:
        logger.info("no_old_state", extra={"fields": {"fallback": "mint events"}})
    blocks = tape.end.number - tape.start.number
    if blocks / max(e.max_span for e in rpc.endpoints) > _MAX_MINT_CALLS:
        return {}
    mints = parse_transfers(
        await rpc.get_logs(
            from_block=tape.start.number,
            to_block=max(alive_at.values(), default=tape.start.number),
            address=list(alive_at),
            topics=[TOPIC_TRANSFER, topic_from_address(ZERO_ADDRESS)],
        )
    )
    births: dict[str, int | None] = {}
    for mint in mints:
        births.setdefault(mint.token, mint.block)
    return births


# -- the closer look ---------------------------------------------------------------------


async def _investigate(rpc: EvmRpc, hunt: Hunt, candidate: _Candidate, settings: RadarSettings) -> Runner | None:
    tape, token = hunt.tape, candidate.info.address
    from_block, to_block = _range_to_read(tape, candidate, settings)
    trading = await read_early_trading(
        rpc, hunt.book, hunt.money, token, from_block=from_block, to_block=to_block, time_of=tape.time_of
    )
    prices = [price for _, price in trading.prices]
    if not prices:
        return None
    start_price = min(statistics.median(prices[:5]), candidate.low_before_peak)
    peak_index, peak_price = candidate.peak
    peak_time = tape.windows[peak_index].timestamp
    best_block, best_price = _sustained_peak(trading.prices)
    if best_price > peak_price:
        peak_price, peak_time = best_price, tape.time_of(best_block)
    if peak_price / start_price < settings.min_multiple:
        return None

    problem = _why_not_real(trading, hunt.money, settings)
    if problem:
        hunt.rejected[token] = problem
        return None

    creation = trading.first_transaction if candidate.is_new and from_block == candidate.born_block else None
    receipts = await rpc.get_receipts([creation]) if creation else {}
    ceiling = peak_price / settings.early_factor
    last_index, last_price = candidate.path[-1]
    return Runner(
        token=candidate.info,
        pools=hunt.book.of_token(token),
        is_new=candidate.is_new,
        born_block=candidate.born_block,
        born_time=tape.time_of(candidate.born_block) if candidate.born_block else None,
        creator=creator_of(receipts.get(creation)) if creation else None,
        start_price=start_price,
        peak_price=peak_price,
        peak_time=peak_time,
        last_price=last_price,
        last_time=tape.windows[last_index].timestamp,
        trading=trading,
        early_buys=[
            buy
            for buy in trading.buys
            if buy.price <= ceiling
            and buy.timestamp <= peak_time
            and _at_least(hunt.money, buy.cost, settings.min_buy_usd)
        ],
    )


def _range_to_read(tape: Tape, candidate: _Candidate, settings: RadarSettings) -> tuple[int, int]:
    """From the token's birth, or some hours before it took off, to the moment
    its price had left the "early" zone for good."""
    peak_index, peak_price = candidate.peak
    ceiling = peak_price / settings.early_factor
    still_low = [index for index, price in candidate.path if index <= peak_index and price <= ceiling]
    if still_low:
        after = [index for index, _ in candidate.path if index > still_low[-1]]
        to_block = tape.windows[after[0] if after else still_low[-1]].to_block
    else:
        to_block = tape.windows[candidate.path[0][0]].to_block
    hours_back = int(settings.early_hours * 3600 / tape.seconds_per_block)
    return max(tape.start.number, to_block - hours_back, candidate.born_block or 0), to_block


def _sustained_peak(prices: Sequence[tuple[int, float]]) -> tuple[int, float]:
    """The highest price five trades in a row agreed on: one absurd trade isn't a peak."""
    if len(prices) < 5:
        return prices[0][0], statistics.median(price for _, price in prices)
    best = max(range(len(prices) - 4), key=lambda i: statistics.median(p for _, p in prices[i : i + 5]))
    return prices[best + 2][0], statistics.median(p for _, p in prices[best : best + 5])


def _why_not_real(trading: EarlyTrading, money: Money, settings: RadarSettings) -> str | None:
    buyers = {buy.wallet for buy in trading.buys}
    if len(buyers) < settings.min_buyers:
        return f"only {len(buyers)} distinct buyers"
    if len(trading.sellers) < max(_MIN_SELLERS, _MIN_SELLER_SHARE * len(buyers)):
        return "almost nobody managed to sell"
    if not _at_least(money, _total(trading.buys), settings.min_volume_usd):
        return "almost no money went into it"
    return None


def _total(buys: Iterable[Buy]) -> float:
    return sum(buy.cost for buy in buys)


def _at_least(money: Money, coins: float, dollars: float) -> bool:
    """True when the chain has no dollar price: an unknown isn't a reason to reject."""
    usd = money.usd(coins)
    return usd is None or usd >= dollars
