"""How much is a wallet worth following? One number, and what it is made of.

The weights are judgement calls, not measurements; `snipe-rugg validate` checks
on past data whether the wallets ranked first really did better afterwards.
"""
from __future__ import annotations

import math
import statistics
from collections.abc import Sequence
from dataclasses import dataclass

from snipe_rugg.radar.early import Buy
from snipe_rugg.radar.money import Money
from snipe_rugg.radar.runners import Hunt, Runner
from snipe_rugg.radar.settings import RadarSettings
from snipe_rugg.radar.trades import WalletRecord

WEIGHTS = {"repeat": 0.30, "precision": 0.20, "wins": 0.20, "profit": 0.15, "copy": 0.15}
_BUSY_FACTOR = 0.4


@dataclass(slots=True, frozen=True)
class Hit:
    """An early purchase of a token that went on to run."""

    runner: Runner
    timestamp: int
    block: int
    cost: float
    entry_price: float
    rank: int
    """1 for the token's very first buyer."""
    seconds_after_first_trade: int
    copy_price: float
    """What the next buyers paid shortly after: the price of someone copying it."""

    @property
    def multiple(self) -> float:
        return self.runner.peak_price / self.entry_price

    @property
    def copy_multiple(self) -> float:
        return self.runner.peak_price / self.copy_price


@dataclass(slots=True, frozen=True)
class Score:
    total: float
    parts: dict[str, float]
    """Each between 0 and 1."""


@dataclass(slots=True, frozen=True)
class Track:
    """The facts a score rests on, whether from one scan or from all of them."""

    discoveries: int
    """Runners found early, several tokens of one creator counting as one."""
    hits: int
    copy_multiples: Sequence[float]
    tokens_bought: int = 0
    wins: int = 0
    losses: int = 0
    profit_usd: float | None = None
    profit_share: float = 0.0
    """Profit over money spent: what is left to judge by on a chain without a dollar price."""
    too_busy: bool = False


def wilson_low(successes: int, total: int, z: float = 1.28) -> float:
    """A cautious success rate: 1 out of 1 proves far less than 50 out of 50.
    (Lower bound of Wilson's interval; z=1.28 is a 90% one-sided confidence.)"""
    if total == 0 or successes == 0:
        return 0.0
    rate = successes / total
    spread = z * math.sqrt(rate * (1 - rate) / total + z * z / (4 * total * total))
    return max(0.0, (rate + z * z / (2 * total) - spread) / (1 + z * z / total))


def collect_hits(hunt: Hunt, settings: RadarSettings) -> dict[str, list[Hit]]:
    """Wallet -> the runners it bought early, biggest run first."""
    hits: dict[str, list[Hit]] = {}
    for runner in hunt.runners:
        ranks: dict[str, int] = {}
        for buy in runner.trading.buys:
            ranks.setdefault(buy.wallet, len(ranks) + 1)
        purchases: dict[str, list[Buy]] = {}
        for buy in runner.early_buys:
            purchases.setdefault(buy.wallet, []).append(buy)
        for wallet, buys in purchases.items():
            cost, amount = sum(b.cost for b in buys), sum(b.amount for b in buys)
            if not cost or not amount:
                continue
            first = buys[0]
            entry = cost * 10**18 / amount
            hits.setdefault(wallet, []).append(
                Hit(
                    runner=runner,
                    timestamp=first.timestamp,
                    block=first.block,
                    cost=cost,
                    entry_price=entry,
                    rank=ranks[wallet],
                    seconds_after_first_trade=first.timestamp - runner.trading.buys[0].timestamp,
                    copy_price=_price_after(runner, first.block, settings.copy_delay / hunt.tape.seconds_per_block)
                    or entry,
                )
            )
    return hits


def _price_after(runner: Runner, block: int, delay_blocks: float) -> float | None:
    return next((price for at, price in runner.trading.prices if at >= block + delay_blocks), None)


def score_wallet(hits: Sequence[Hit], record: WalletRecord | None, money: Money) -> Score:
    # Several tokens from one creator are one discovery, not several.
    discoveries = len({hit.runner.creator or hit.runner.token.address for hit in hits})
    multiples = [hit.copy_multiple for hit in hits]
    if record is None or not record.positions:
        return grade(Track(discoveries, len(hits), multiples, too_busy=record is not None and record.too_busy))
    return grade(
        Track(
            discoveries,
            len(hits),
            multiples,
            tokens_bought=record.tokens_bought,
            wins=record.wins,
            losses=record.losses,
            profit_usd=money.usd(record.profit),
            profit_share=record.profit / record.invested if record.invested else 0.0,
            too_busy=record.too_busy,
        )
    )


def grade(track: Track) -> Score:
    parts = dict.fromkeys(WEIGHTS, 0.0)
    parts["repeat"] = 1 - 0.5**track.discoveries
    if track.copy_multiples:
        parts["copy"] = min(1.0, math.log2(max(1.0, statistics.median(track.copy_multiples))) / 4)
    bought = track.tokens_bought
    parts["precision"] = min(1.0, wilson_low(min(track.hits, bought), bought) / 0.4)
    parts["wins"] = min(1.0, wilson_low(track.wins, track.wins + track.losses) / 0.6)
    parts["profit"] = _profit_part(track)
    total = 100 * sum(WEIGHTS[name] * value for name, value in parts.items())
    return Score(round(total * (_BUSY_FACTOR if track.too_busy else 1), 1), parts)


def _profit_part(track: Track) -> float:
    """0 at break-even, half around a thousand dollars, full at ten thousand."""
    if track.profit_usd is not None:
        return min(1.0, math.log10(1 + max(0.0, track.profit_usd) / 100) / 2)
    return min(1.0, max(0.0, track.profit_share) / 3)
