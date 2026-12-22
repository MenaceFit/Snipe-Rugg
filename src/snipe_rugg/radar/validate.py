"""Is following these wallets worth anything?

The radar chooses wallets on one period and is judged on the next: what they
bought then, at the price of somebody following them, against other early buyers
of the same runners drawn at random. Alerts are decided and measured by the same
code as live ones.
"""
from __future__ import annotations

import asyncio
import math
import random
import statistics
from collections import defaultdict
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field

from snipe_rugg.evm.blocks import BlockClock
from snipe_rugg.evm.decode import Swap
from snipe_rugg.evm.rpc import EvmRpc
from snipe_rugg.radar.desk import HOUR, Desk, Kind
from snipe_rugg.radar.early import swaps_of
from snipe_rugg.radar.liquidity import when_withdrawn
from snipe_rugg.radar.money import appraise
from snipe_rugg.radar.outcomes import (
    MARKS,
    FollowUp,
    Results,
    begin,
    carry_on,
    once_per_token,
    summarize,
)
from snipe_rugg.radar.pools import Pool, PoolBook
from snipe_rugg.radar.scan import BOT, RISKY, Scan, people_among, scan_chain
from snipe_rugg.radar.settings import RadarSettings
from snipe_rugg.radar.tape import Tape, record_tape
from snipe_rugg.radar.trades import Trade, read_ledger

_MIN_POOL_SWAPS = 2
_DRAWS = 300
_TOKENS_AT_ONCE = 12

Signals = list[tuple[Kind, FollowUp]]


@dataclass(slots=True)
class Group:
    wallets: list[str] = field(default_factory=list)
    signals: Signals = field(default_factory=list)

    @property
    def results(self) -> list[Results]:
        return summarize(self.signals)


@dataclass(slots=True)
class Validation:
    scan: Scan
    cut: int
    end: int
    chosen: Group = field(default_factory=Group)
    others: Group = field(default_factory=Group)
    luck: float | None = None
    """How often as many of these people, drawn at random, do as well as the chosen ones.
    None when there is nothing to compare."""
    unmeasured: int = 0
    """Purchases whose price couldn't be followed."""


async def validate(
    rpc: EvmRpc,
    clock: BlockClock,
    settings: RadarSettings | None = None,
    *,
    hours: float = 36,
    count: int = 20,
    against: int = 60,
    native_symbol: str | None = None,
    report: Callable[[str], None] = lambda step: None,
) -> Validation:
    """`count` people chosen on what happened until `hours` ago, against as many as
    `against` others."""
    settings = settings or RadarSettings()
    head = await clock.head()
    cut = int(head.timestamp - hours * HOUR)
    scan = await scan_chain(rpc, clock, settings, until=cut, native_symbol=native_symbol, report=report)
    result = Validation(scan, cut, head.timestamp)

    person_of = {w: cluster.wallets[0] for cluster in scan.clusters for w in cluster.wallets}
    result.chosen.wallets = _choose(scan, person_of, count)
    rest = sorted(set(scan.hits) - set(result.chosen.wallets))
    random.Random(0).shuffle(rest)  # the same ones every time
    result.others.wallets = await people_among(rpc, scan, rest, against) if rest else []
    if not result.chosen.wallets:
        return result

    report(f"reading what {len(result.chosen.wallets)} chosen wallets and {len(result.others.wallets)} others bought since")
    trades, follow_ups = await _purchases_since(rpc, clock, scan, result, settings, native_symbol)
    result.unmeasured = sum(t.is_buy for t in trades) - len(follow_ups)

    def replay(wallets: Collection[str]) -> Signals:
        """The alerts somebody following these wallets would have had."""
        desk = Desk(groups=person_of)
        told: Signals = []
        for trade in trades:
            signal = desk.see(trade) if trade.wallet in wallets else None
            if signal and signal.kind is not Kind.EXIT and trade in follow_ups:
                told.append((signal.kind, follow_ups[trade]))
        return told

    result.chosen.signals = replay(set(result.chosen.wallets))
    result.others.signals = replay(set(result.others.wallets))
    result.luck = _luck(result, replay, {trade.wallet for trade in follow_ups}, person_of)
    return result


def _choose(scan: Scan, person_of: dict[str, str], count: int) -> list[str]:
    """The best people, with their other wallets, as `follow --top` does."""
    chosen: dict[str, None] = {}
    people: set[str] = set()
    for entry in scan.wallets:
        if len(people) >= count:
            break
        if {BOT, RISKY} & set(entry.labels) or entry.wallet in chosen:
            continue
        people.add(person_of.get(entry.wallet, entry.wallet))
        own = scan.clusters[entry.cluster].wallets if entry.cluster is not None else [entry.wallet]
        chosen.update(dict.fromkeys(own))
    return list(chosen)


async def _purchases_since(
    rpc: EvmRpc, clock: BlockClock, scan: Scan, result: Validation, settings: RadarSettings, native_symbol: str | None
) -> tuple[list[Trade], dict[Trade, FollowUp]]:
    """Everything these wallets traded since the cut, and what became of each purchase."""
    book = scan.hunt.book
    tape = await record_tape(rpc, clock, lookback=result.end - result.cut, samples=settings.samples)
    await book.learn_from_swaps((swap for window in tape.windows for swap in window.swaps), min_swaps=_MIN_POOL_SWAPS)
    money = await appraise(rpc, tape, book, native_symbol=native_symbol)
    ledger = await read_ledger(rpc, book, money, tape, [*result.chosen.wallets, *result.others.wallets])

    def counts(trade: Trade) -> bool:
        worth = money.usd(trade.coins)
        return not trade.is_buy or worth is None or worth >= settings.min_buy_usd

    trades = [trade for record in ledger.records.values() if not record.too_busy for trade in record.trades if counts(trade)]
    trades.sort(key=lambda trade: (trade.block, trade.tx_hash))
    return trades, await _follow_all(rpc, book, tape, [t for t in trades if t.is_buy], settings.copy_delay)


async def _follow_all(
    rpc: EvmRpc, book: PoolBook, tape: Tape, purchases: Sequence[Trade], delay: float
) -> dict[Trade, FollowUp]:
    by_token: dict[str, list[Trade]] = defaultdict(list)
    for trade in purchases:
        by_token[trade.token].append(trade)
    gate = asyncio.Semaphore(_TOKENS_AT_ONCE)
    behind = math.ceil(delay / tape.seconds_per_block)
    a_day = math.ceil(max(MARKS.values()) / tape.seconds_per_block)
    found: dict[Trade, FollowUp] = {}

    async def follow(token: str, bought: list[Trade]) -> None:
        pools = {pool.id: pool for pool in book.of_token(token)}
        last = min(tape.end.number, bought[-1].block + behind + a_day)
        async with gate:
            swaps = await swaps_of(rpc, pools.values(), bought[0].block, last) if pools else []
            gone = await _withdrawals(rpc, token, pools, swaps, last)
        for trade in bought:
            started = trade.timestamp + round(delay)
            if tape.end.timestamp - started < min(MARKS.values()):
                continue
            entry = trade.block + behind
            start = begin(token, pools, _between(swaps, trade.block, entry), started=started, block=entry)
            if start is not None:
                after = [swap for swap in _between(swaps, entry + 1, entry + a_day) if swap.pool == start.pool.id]
                left = gone.get(start.pool.id)
                found[trade] = carry_on(start, after, tape.end, tape.time_of, gone=left if left and left > entry else None)

    await asyncio.gather(*(follow(token, bought) for token, bought in by_token.items()))
    return found


async def _withdrawals(
    rpc: EvmRpc, token: str, pools: Mapping[str, Pool], swaps: Iterable[Swap], until: int
) -> dict[str, int]:
    """When the liquidity of each of these pools left, for those it left."""
    latest = {swap.pool: swap for swap in swaps}
    blocks = {pool: await when_withdrawn(rpc, token, pools[pool], swap, until) for pool, swap in latest.items()}
    return {pool: block for pool, block in blocks.items() if block is not None}


def _between(swaps: Sequence[Swap], first: int, last: int) -> list[Swap]:
    return [swap for swap in swaps if first <= swap.block <= last]


def _luck(
    result: Validation, replay: Callable[[Collection[str]], Signals], buyers: Collection[str], person_of: dict[str, str]
) -> float | None:
    """`buyers`: the wallets that bought something worth measuring."""
    if not result.chosen.signals or not result.others.signals:
        return None
    people: dict[str, list[str]] = defaultdict(list)
    for wallet in sorted(buyers):
        people[person_of.get(wallet, wallet)].append(wallet)
    size = len({person_of.get(wallet, wallet) for wallet in result.chosen.wallets} & people.keys())
    goal, draw = _climb(result.chosen.signals), random.Random(1)
    as_good = sum(
        _climb(replay({w for person in draw.sample(sorted(people), size) for w in people[person]})) >= goal for _ in range(_DRAWS)
    )
    return (as_good + 1) / (_DRAWS + 1)


def _climb(signals: Signals) -> float:
    """How high the tokens went after the alerts, typically, in doublings."""
    tokens = once_per_token(follow_up for _, follow_up in signals)
    return statistics.fmean(math.log2(token.peak) for token in tokens) if tokens else 0.0
