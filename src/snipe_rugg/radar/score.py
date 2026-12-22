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
    distinct = len({hit.runner.creator or hit.runner.token.address for hit in hits})
    parts = dict.fromkeys(WEIGHTS, 0.0)
    parts["repeat"] = 1 - 0.5**distinct
    parts["copy"] = min(1.0, math.log2(max(1.0, statistics.median(h.copy_multiple for h in hits))) / 4) if hits else 0.0
    if record is not None and record.positions:
        parts["precision"] = min(1.0, wilson_low(min(len(hits), record.tokens_bought), record.tokens_bought) / 0.4)
        parts["wins"] = min(1.0, wilson_low(record.wins, record.wins + record.losses) / 0.6)
        parts["profit"] = _profit_part(record, money)
    total = 100 * sum(WEIGHTS[name] * value for name, value in parts.items())
    if record is not None and record.too_busy:
        total *= _BUSY_FACTOR
    return Score(round(total, 1), parts)


def _profit_part(record: WalletRecord, money: Money) -> float:
    """0 at break-even, half around a thousand dollars, full at ten thousand."""
    dollars = money.usd(record.profit)
    if dollars is not None:
        return min(1.0, math.log10(1 + max(0.0, dollars) / 100) / 2)
    return min(1.0, max(0.0, record.profit / record.invested) / 3) if record.invested else 0.0
