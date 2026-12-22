"""Which trades of the followed wallets deserve an alert?

Somebody's first purchase of a token does, their tenth doesn't. Several people
buying the same token within hours is the strongest signal there is, provided
they really are several: wallets linked to each other count as one person.
"""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from enum import StrEnum

from snipe_rugg.radar.trades import Trade

HOUR = 3600


class Kind(StrEnum):
    BUY = "buy"
    CONVERGENCE = "convergence"
    EXIT = "exit"


@dataclass(slots=True, frozen=True)
class Signal:
    kind: Kind
    trade: Trade
    wallets: tuple[str, ...]
    """Whoever is concerned, this trade's wallet first."""
    people: int = 1
    """How many distinct people are in, this one included unless they just left."""
    multiple: float | None = None
    """Exit: selling price over purchase price. None when one of them is unknown."""

    @property
    def token(self) -> str:
        return self.trade.token


@dataclass(slots=True)
class _Stake:
    """What a person did with a token."""

    wallet: str
    since: int
    told_until: int = -1
    """Trades up to this block were already told about, before a restart."""
    left: bool = False
    bought: int = 0
    spent: float = 0.0
    sold: int = 0
    received: float = 0.0
    priced: bool = True

    def add(self, trade: Trade) -> None:
        self.priced = self.priced and trade.coins is not None
        if trade.is_buy:
            self.bought += trade.amount
            self.spent += trade.coins or 0.0
        else:
            self.sold += trade.amount
            self.received += trade.coins or 0.0

    @property
    def multiple(self) -> float | None:
        if not (self.priced and self.bought and self.sold and self.spent):
            return None
        return (self.received / self.sold) / (self.spent / self.bought)


@dataclass(slots=True)
class Desk:
    window: float = 6 * HOUR
    """Purchases further apart than this don't make a convergence."""
    leaving: float = 0.5
    """Share of a position sold that counts as leaving."""
    groups: dict[str, str] = field(default_factory=dict)
    """Wallet -> the person it belongs to, for wallets known to be linked."""
    _stakes: dict[str, dict[str, _Stake]] = field(default_factory=dict)
    """Token -> person -> what they hold of it."""

    @property
    def holders(self) -> dict[str, list[str]]:
        """Token -> wallets that bought it and haven't left, first one first."""
        held = {token: [s.wallet for s in stakes.values() if not s.left] for token, stakes in self._stakes.items()}
        return {token: wallets for token, wallets in held.items() if wallets}

    def see(self, trade: Trade) -> Signal | None:
        person = self.groups.get(trade.wallet, trade.wallet)
        stake = self._stakes.get(trade.token, {}).get(person)
        if stake and trade.block <= stake.told_until:
            stake.add(trade)
            return None
        if not trade.is_buy:
            return self._sale(trade, stake) if stake and not stake.left else None
        if stake and not stake.left:
            stake.add(trade)
            return None
        stakes = self._stakes.setdefault(trade.token, {})
        others = [s.wallet for s in stakes.values() if not s.left and trade.timestamp - s.since <= self.window]
        stakes[person] = _Stake(trade.wallet, trade.timestamp)
        stakes[person].add(trade)
        kind = Kind.CONVERGENCE if others else Kind.BUY
        return Signal(kind, trade, (trade.wallet, *others), 1 + len(others))

    def _sale(self, trade: Trade, stake: _Stake) -> Signal | None:
        stake.add(trade)
        if stake.sold < self.leaving * stake.bought:
            return None
        stake.left = True
        remaining = sum(not s.left for s in self._stakes[trade.token].values())
        return Signal(Kind.EXIT, trade, (trade.wallet,), remaining, stake.multiple)

    def restore(self, token: str, wallets: Iterable[str], timestamp: int, *, block: int, left: bool = False) -> None:
        """What was told about before the program was restarted, oldest first."""
        stakes = self._stakes.setdefault(token, {})
        for wallet in wallets:
            stake = stakes.setdefault(self.groups.get(wallet, wallet), _Stake(wallet, timestamp))
            stake.told_until = max(stake.told_until, block)
            stake.left = left

    def forget_before(self, timestamp: int) -> None:
        for token in [t for t, stakes in self._stakes.items() if all(s.since < timestamp for s in stakes.values())]:
            del self._stakes[token]
