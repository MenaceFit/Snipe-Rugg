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
from collections import Counter, defaultdict
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field

from snipe_rugg.evm.abi import ZERO_ADDRESS
from snipe_rugg.evm.blocks import BlockClock
from snipe_rugg.evm.decode import Swap, Transfer
from snipe_rugg.evm.history import find_births
from snipe_rugg.evm.rpc import EvmRpc, EvmRpcError, NoUsableEndpoint
from snipe_rugg.evm.tokens import TokenInfo, describe_tokens
from snipe_rugg.radar.early import Buy, EarlyTrading, read_early_trading, read_prices, swaps_of
from snipe_rugg.radar.liquidity import when_withdrawn
from snipe_rugg.radar.money import ONE_COIN, Money, appraise
from snipe_rugg.radar.pools import Pool, PoolBook
from snipe_rugg.radar.settings import RadarSettings
from snipe_rugg.radar.tape import DAY, Tape, record_tape

logger = logging.getLogger(__name__)

__all__ = ["Candidate", "Hunt", "RadarSettings", "Runner", "hunt_runners", "survey"]

_MIN_SWAPS_SEEN = 5
_MIN_POOL_SWAPS = 3
_RISING_ON_TAPE = 2.0
_SILENT_SAMPLES = 2
"""A token missing from this many first samples may well be new."""
_MIN_SELLERS = 3
_MIN_SELLER_SHARE = 0.05
_MIN_TURNOVER = 0.01
_ENOUGH_VOLUME_USD = 25_000.0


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
    withdrawn_time: int | None = None
    """When its liquidity left, after which nobody could sell."""

    @property
    def multiple(self) -> float:
        return self.peak_price / self.start_price

    @property
    def now_vs_peak(self) -> float:
        return 0.0 if self.withdrawn_time else self.last_price / self.peak_price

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
    births_known: bool = True
    """False when no node remembers what existed as the period began: new tokens are guesses."""
    runners: list[Runner] = field(default_factory=list)
    withdrawn: list[Runner] = field(default_factory=list)
    """Those that took off until somebody took the liquidity away: no find to be proud of."""
    rejected: dict[str, str] = field(default_factory=dict)
    """Tokens whose price took off but that aren't real runners, and why."""


@dataclass(slots=True)
class Candidate:
    """A token that climbed, or is new, as far as the samples tell."""

    info: TokenInfo
    path: list[tuple[int, float]]
    """(window index, price), as sampled."""
    is_new: bool
    born_block: int | None = None
    promise: float = 1.0
    """Estimated climb: the one sampled, or for a new token already high when
    first sampled, its value against what launches usually start from there."""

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
    report: Callable[[str], None] = lambda step: None,
) -> Hunt:
    """`report` receives a line at each step, for whoever is waiting."""
    settings = settings or RadarSettings()
    hunt, candidates = await survey(rpc, clock, settings, until=until, native_symbol=native_symbol, report=report)
    candidates = candidates[: settings.max_candidates]
    novelty = "new" if hunt.births_known else "maybe new"
    report(f"{hunt.tokens_seen} tokens, {hunt.new_tokens} of them {novelty}; reading {len(candidates)} in full")
    gate = asyncio.Semaphore(4)

    async def investigate(candidate: Candidate) -> Runner | None:
        async with gate:
            try:
                return await _investigate(rpc, hunt, candidate, settings)
            except EvmRpcError as exc:
                hunt.rejected[candidate.info.address] = f"could not be read in full: {exc}"
                return None

    found = await asyncio.gather(*(investigate(c) for c in candidates))
    runners = sorted((r for r in found if r), key=lambda r: r.multiple, reverse=True)
    hunt.withdrawn = [r for r in runners if r.withdrawn_time]
    hunt.runners = [r for r in runners if not r.withdrawn_time][: settings.max_runners]
    return hunt


async def survey(
    rpc: EvmRpc,
    clock: BlockClock,
    settings: RadarSettings,
    *,
    until: int | None = None,
    native_symbol: str | None = None,
    report: Callable[[str], None] = lambda step: None,
) -> tuple[Hunt, list[Candidate]]:
    """The cheap half of a hunt: the chain's trading as sampled, and the tokens
    that deserve to be read in full, most promising first."""
    report("sampling recent trades")
    tape = await record_tape(
        rpc, clock, lookback=settings.lookback_days * DAY, samples=settings.samples, until=until
    )
    report(f"{tape.swap_count:,} trades sampled ({tape.coverage:.0%} of the period); identifying pools")
    book = PoolBook(rpc)
    await book.learn_from_swaps((swap for window in tape.windows for swap in window.swaps), min_swaps=_MIN_POOL_SWAPS)
    money = await appraise(rpc, tape, book, native_symbol=native_symbol)
    hunt = Hunt(tape, money, book)

    report(f"{len(book.pools)} pools; looking for tokens that took off")
    return hunt, await _candidates(rpc, hunt, settings)


# -- which tokens deserve a closer look ------------------------------------------------


async def _candidates(rpc: EvmRpc, hunt: Hunt, settings: RadarSettings) -> list[Candidate]:
    seen = _swaps_per_token(hunt)
    tokens = [t for t, swaps in seen.items() if swaps >= _MIN_SWAPS_SEEN and t in hunt.money.series and not hunt.money.is_money(t)]
    hunt.tokens_seen = len(tokens)
    infos = await describe_tokens(rpc, tokens)
    paths = {t: _path(hunt, t) for t in tokens}
    is_new = await _newcomers(rpc, hunt, {t: paths[t][0][0] for t in tokens})
    candidates = [Candidate(infos[t], paths[t], is_new[t]) for t in tokens]
    new = [c for c in candidates if c.is_new]
    hunt.new_tokens = len(new)

    usual = _usual_launch(hunt, new, settings)
    for c in candidates:
        above_usual = _value(c.info, c.peak[1]) / usual if c.is_new and usual else 1.0
        c.promise = max(c.multiple, above_usual)
    promising = [c for c in candidates if c.is_new or c.multiple >= _RISING_ON_TAPE]
    return sorted(
        promising, key=lambda c: (c.multiple >= _RISING_ON_TAPE, c.promise, hunt.money.support(c.info.address)), reverse=True
    )


def _usual_launch(hunt: Hunt, new: Sequence[Candidate], settings: RadarSettings) -> float | None:
    """A new token already high in its first sample only shows its climb in its own
    first trades. On one chain most launches start from about the same valuation,
    so being worth many times the usual is what makes such a token worth reading.
    Tokens nobody really trades, or that may not be new, tell nothing about it."""
    if not hunt.births_known:
        return None
    volumes = {c.info.address: hunt.money.usd(hunt.money.support(c.info.address)) for c in new}
    traded = [c for c in new if (volume := volumes[c.info.address]) is None or volume >= settings.min_volume_usd]
    return statistics.quantiles([_value(c.info, c.path[0][1]) for c in traded], n=4)[0] if len(traded) > 3 else None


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


async def _newcomers(rpc: EvmRpc, hunt: Hunt, first_seen: dict[str, int]) -> dict[str, bool]:
    """Which tokens did not exist yet when the period began?"""
    try:
        existed = await rpc.codes_at([(token, hunt.tape.start.number) for token in first_seen])
    except NoUsableEndpoint:
        hunt.births_known = False
        # No node remembers that far back. Being absent from the first samples is
        # the best clue there is; the first transfer of those worth reading decides.
        return {token: index >= _SILENT_SAMPLES for token, index in first_seen.items()}
    return {token: not old for token, old in zip(first_seen, existed, strict=True)}


def _creates(transfer: Transfer | None, token: TokenInfo) -> bool:
    """The mint of the initial supply, not of a few more units of an old token."""
    return transfer is not None and transfer.sender == ZERO_ADDRESS and transfer.amount * 2 >= token.supply


# -- the closer look ---------------------------------------------------------------------


async def _investigate(rpc: EvmRpc, hunt: Hunt, candidate: Candidate, settings: RadarSettings) -> Runner | None:
    tape, token = hunt.tape, candidate.info.address
    trading = await _read_beginnings(rpc, hunt, candidate, settings)
    prices = [price for _, price in trading.prices]
    if not prices:
        return None
    start_price = min(statistics.median(prices[:5]), candidate.low_before_peak)
    peak_index, peak_price = candidate.peak
    peak_time = tape.windows[peak_index].timestamp
    best_block, best_price = _sustained_peak(trading.prices)
    if best_price > peak_price:
        peak_price, peak_time = best_price, tape.time_of(best_block)
    if peak_price < start_price * settings.min_multiple / 2:
        return None

    problem = _why_not_real(trading, hunt.money, _value(candidate.info, peak_price), settings)
    if problem:
        if peak_price >= start_price * settings.min_multiple:
            hunt.rejected[token] = problem
        return None

    ceiling = peak_price / settings.early_factor
    early_buys = [
        buy
        for buy in trading.buys
        if buy.price <= ceiling
        and buy.timestamp <= peak_time
        and _at_least(hunt.money, buy.cost, settings.min_buy_usd)
    ]
    top_block, top_price = await _peak_between_samples(rpc, hunt, candidate, trading)
    if top_price > peak_price:
        peak_price, peak_time = top_price, tape.time_of(top_block)
    if peak_price < start_price * settings.min_multiple:
        return None
    last_index, last_price = candidate.path[-1]
    gone = await _withdrawn(rpc, hunt, token, tape.windows[last_index].from_block)
    return Runner(
        token=candidate.info,
        pools=hunt.book.of_token(token),
        is_new=candidate.is_new,
        born_block=candidate.born_block,
        born_time=tape.time_of(candidate.born_block) if candidate.born_block else None,
        creator=await _creator(rpc, token, candidate.born_block) if candidate.born_block else None,
        start_price=start_price,
        peak_price=peak_price,
        peak_time=peak_time,
        last_price=last_price,
        last_time=tape.windows[last_index].timestamp,
        trading=trading,
        early_buys=early_buys,
        withdrawn_time=tape.time_of(gone) if gone else None,
    )


async def _withdrawn(rpc: EvmRpc, hunt: Hunt, token: str, last_seen: int) -> int | None:
    """The block its liquidity left in, before the end of the period."""
    end = hunt.tape.end.number
    pools = {pool.id: pool for pool in hunt.book.of_token(token)}
    trades: dict[str, list[Swap]] = defaultdict(list)
    for swap in await swaps_of(rpc, pools.values(), last_seen, end):
        trades[swap.pool].append(swap)
    if not trades:
        return None
    main = max(trades, key=lambda pool: len(trades[pool]))
    return await when_withdrawn(rpc, token, pools[main], trades[main][-1], end)


async def _peak_between_samples(
    rpc: EvmRpc, hunt: Hunt, candidate: Candidate, trading: EarlyTrading
) -> tuple[int, float]:
    """The samples only bracket the top; every trade between them shows it."""
    windows, index = hunt.tape.windows, candidate.peak[0]
    from_block = max(trading.to_block + 1, windows[max(0, index - 1)].from_block)
    to_block = windows[min(len(windows) - 1, index + 1)].to_block
    if from_block > to_block:
        return 0, 0.0
    prices = await read_prices(
        rpc,
        hunt.book,
        hunt.money,
        candidate.info.address,
        from_block=from_block,
        to_block=to_block,
        time_of=hunt.tape.time_of,
    )
    return _sustained_peak(prices) if prices else (0, 0.0)


async def _read_beginnings(
    rpc: EvmRpc, hunt: Hunt, candidate: Candidate, settings: RadarSettings
) -> EarlyTrading:
    """Every trade from the token's birth, or some hours before it took off, to
    the moment its price had left the "early" zone for good."""
    tape, token = hunt.tape, candidate.info.address
    to_block = _end_of_the_early_zone(tape, candidate, settings)
    earliest = max(tape.start.number, to_block - int(settings.early_hours * 3600 / tape.seconds_per_block))

    async def read(from_block: int) -> EarlyTrading:
        return await read_early_trading(
            rpc, hunt.book, hunt.money, token, from_block=from_block, to_block=to_block, time_of=tape.time_of
        )

    if not candidate.is_new:
        return await read(earliest)
    # Nearly every token is minted shortly before its first trades: reading from the
    # sample before it was first seen shows the mint at no extra cost.
    first = candidate.path[0][0]
    from_block = max(earliest, tape.windows[first - 1].from_block if first else tape.start.number)
    trading = await read(from_block)
    if _creates(trading.first_transfer, candidate.info):
        candidate.born_block = trading.first_transfer.block  # type: ignore[union-attr]
        return trading
    # It has a past: sold on a launch curve for hours, or simply not new after all.
    try:
        births = await find_births(rpc, {token: tape.windows[first].to_block}, after=tape.start.number)
    except NoUsableEndpoint:
        births = {}
    candidate.born_block = births.get(token)
    since = max(earliest, candidate.born_block or 0)
    if since < from_block:
        trading = await read(since)
    if candidate.born_block is None and _creates(trading.first_transfer, candidate.info):
        candidate.born_block = trading.first_transfer.block  # type: ignore[union-attr]
    candidate.is_new = candidate.born_block is not None
    return trading


def _end_of_the_early_zone(tape: Tape, candidate: Candidate, settings: RadarSettings) -> int:
    peak_index, peak_price = candidate.peak
    ceiling = peak_price / settings.early_factor
    still_low = [index for index, price in candidate.path if index <= peak_index and price <= ceiling]
    if not still_low:
        return tape.windows[candidate.path[0][0]].to_block
    after = [index for index, _ in candidate.path if index > still_low[-1]]
    return tape.windows[after[0] if after else still_low[-1]].to_block


def _sustained_peak(prices: Sequence[tuple[int, float]]) -> tuple[int, float]:
    """The highest price five trades in a row agreed on: one absurd trade isn't a peak."""
    if len(prices) < 5:
        return prices[0][0], statistics.median(price for _, price in prices)
    best = max(range(len(prices) - 4), key=lambda i: statistics.median(p for _, p in prices[i : i + 5]))
    return prices[best + 2][0], statistics.median(p for _, p in prices[best : best + 5])


async def _creator(rpc: EvmRpc, token: str, born_block: int) -> str | None:
    """Who sent the transaction that created the token."""
    logs = await rpc.get_logs(from_block=born_block, to_block=born_block, address=token)
    if not logs:
        return None
    creation = logs[0]["transactionHash"]
    sender = (await rpc.get_receipts([creation])).get(creation, {}).get("from")
    return sender.lower() if sender else None


def _why_not_real(trading: EarlyTrading, money: Money, peak_value: float, settings: RadarSettings) -> str | None:
    buyers = {buy.wallet for buy in trading.buys}
    if len(buyers) < settings.min_buyers:
        return f"only {len(buyers)} distinct buyers"
    if len(trading.sellers) < max(_MIN_SELLERS, _MIN_SELLER_SHARE * len(buyers)):
        return "almost nobody managed to sell"
    if not _at_least(money, trading.volume, settings.min_volume_usd):
        return "almost no money went into it"
    # Moving a price takes money in proportion to the liquidity behind it: a
    # valuation reached on a sliver of trading could never have been cashed in.
    if trading.volume < _MIN_TURNOVER * peak_value and not _more_than(money, trading.volume, _ENOUGH_VOLUME_USD):
        return "its price climbed on almost no trading"
    return None


def _at_least(money: Money, coins: float, dollars: float) -> bool:
    """True when the chain has no dollar price: an unknown isn't a reason to reject."""
    usd = money.usd(coins)
    return usd is None or usd >= dollars


def _more_than(money: Money, coins: float, dollars: float) -> bool:
    usd = money.usd(coins)
    return usd is not None and usd > dollars
