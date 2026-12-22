"""What did these wallets really do over the period? Every trade, priced.

A wallet that hit a runner may simply buy everything, or lose on the rest: only
its whole record tells. Token transfers in and out of the wallets list their
transactions, each receipt holds the pool swaps that price them, and a position
is only judged when all of its tokens were bought and sold in plain sight.
"""
from __future__ import annotations

import asyncio
import logging
from collections import Counter, defaultdict
from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any

from snipe_rugg.evm.abi import (
    POOL_CREATION_TOPICS,
    TOPIC_TRANSFER,
    TOPIC_USER_OPERATION,
    topic_from_address,
)
from snipe_rugg.evm.decode import Transfer, parse_swaps, parse_transfers
from snipe_rugg.evm.rpc import EvmRpc, FilterTooLarge
from snipe_rugg.radar.money import ONE_COIN, Money
from snipe_rugg.radar.pools import PoolBook
from snipe_rugg.radar.tape import DAY, Tape

logger = logging.getLogger(__name__)

WIN_MARGIN = 0.05
"""Below this gain a trade only paid its gas and fees back."""
_LOOSE_CHANGE = 0.02
"""Transfer taxes and rounding leave small gaps between what was bought and sold."""
_ABSORBABLE = 0.25
"""Share of a day's trading a holder could plausibly sell into."""
_USUAL_SERVICE = 3
"""Purchases made through somebody else before it looks like the wallet's way of trading."""


@dataclass(slots=True, frozen=True)
class Trade:
    wallet: str
    token: str
    is_buy: bool
    amount: int
    coins: float | None
    """None: a sale whose proceeds left no trace (native coins paid by a launch curve)."""
    timestamp: int
    tx_hash: str
    buyer: str = ""
    """Who sent the transaction, when neither the wallet nor its money did."""
    block: int = 0


@dataclass(slots=True, frozen=True)
class Movement:
    """Tokens that changed hands without the wallet buying or selling them."""

    wallet: str
    other: str
    token: str
    amount: int
    """Positive when received."""
    timestamp: int
    tx_hash: str


@dataclass(slots=True)
class Position:
    """Everything a wallet did with one token."""

    token: str
    bought: int = 0
    cost: float = 0.0
    sold: int = 0
    proceeds: float = 0.0
    open_value: float = 0.0
    first_trade: int = 0
    last_trade: int = 0
    buys: int = 0
    certain: bool = True
    """Every token came from a priced purchase and left, if it did, through a priced sale."""

    @property
    def profit(self) -> float:
        return self.proceeds + self.open_value - self.cost

    @property
    def won(self) -> bool | None:
        return self.profit > WIN_MARGIN * self.cost if self.certain else None

    @property
    def held_seconds(self) -> int:
        return self.last_trade - self.first_trade


@dataclass(slots=True)
class WalletRecord:
    wallet: str
    since: int
    """Timestamp the record starts at."""
    transactions: int = 0
    too_busy: bool = False
    """Trades too much to be read, and to be a person."""
    not_read: bool = False
    through_service: bool = False
    """Somebody else sends its transactions for it: a trading bot, a relayer."""
    trades: list[Trade] = field(default_factory=list)
    movements: list[Movement] = field(default_factory=list)
    positions: list[Position] = field(default_factory=list)

    @property
    def judged(self) -> list[Position]:
        return [p for p in self.positions if p.certain]

    @property
    def wins(self) -> int:
        return sum(p.won is True for p in self.positions)

    @property
    def losses(self) -> int:
        return sum(p.won is False for p in self.positions)

    @property
    def win_rate(self) -> float | None:
        judged = self.wins + self.losses
        return self.wins / judged if judged else None

    @property
    def invested(self) -> float:
        return sum(p.cost for p in self.judged)

    @property
    def profit(self) -> float:
        return sum(p.profit for p in self.judged)

    @property
    def tokens_bought(self) -> int:
        return sum(p.buys > 0 for p in self.positions)


@dataclass(slots=True)
class Ledger:
    records: dict[str, WalletRecord] = field(default_factory=dict)
    transfers: list[Transfer] = field(default_factory=list)
    """Every token transfer to or from these wallets, money included."""


async def read_ledger(
    rpc: EvmRpc,
    book: PoolBook,
    money: Money,
    tape: Tape,
    wallets: Sequence[str],
    *,
    max_transactions: int = 300,
    max_receipts: int = 5_000,
    max_calls: int = 400,
    dead_after: int = DAY,
    worthless: Collection[str] = (),
) -> Ledger:
    """The record of each wallet over the tape's period, or as much of its end as
    `max_calls` log queries can cover. `worthless`: tokens nobody can sell any more."""
    end = tape.end.number
    affordable = max_calls * rpc.log_span // 2
    from_block = max(tape.start.number, end - affordable + 1)
    transfers = await transfers_of_wallets(rpc, wallets, from_block, end)
    records = {wallet: WalletRecord(wallet, tape.time_of(from_block)) for wallet in wallets}

    blocks: dict[str, int] = {}
    hashes: dict[str, list[str]] = defaultdict(list)
    for t in transfers:
        if money.is_money(t.token) or t.token in book.emitters:
            continue  # moving coins around, or liquidity shares
        blocks[t.tx_hash] = t.block
        for wallet in {t.sender, t.recipient} & records.keys():
            hashes[wallet].append(t.tx_hash)
    # Calmest first: the budget then covers the most wallets, and the most human ones.
    wanted: dict[str, None] = {}
    unique = {wallet: list(dict.fromkeys(hashes[wallet])) for wallet in records}
    for wallet, own in sorted(unique.items(), key=lambda item: len(item[1])):
        record = records[wallet]
        record.transactions = len(own)
        record.too_busy = len(own) > max_transactions
        record.not_read = not record.too_busy and len(wanted) + len(own) > max_receipts
        if not record.too_busy and not record.not_read:
            wanted.update(dict.fromkeys(own))

    receipts = await rpc.get_receipts(list(wanted))
    await book.learn_from_receipts(receipts)
    read = {w for w, record in records.items() if not record.too_busy and not record.not_read}
    reader = TradeReader(book, money, read)
    unpriced = [tx for tx, receipt in receipts.items() if reader.needs_value(receipt)]
    values = {
        tx: int(body.get("value") or "0x0", 16) for tx, body in (await rpc.get_transactions(unpriced)).items()
    }
    for tx in sorted(receipts, key=lambda tx: (blocks[tx], tx)):
        trades, movements = reader.read(receipts[tx], values.get(tx, 0), tape.time_of(blocks[tx]))
        for trade in trades:
            records[trade.wallet].trades.append(trade)
        for movement in movements:
            records[movement.wallet].movements.append(movement)
    for record in records.values():
        _set_baits_apart(record)
        record.positions = _positions(record, money, tape, dead_after, worthless)
    return Ledger(records, transfers)


async def transfers_of_wallets(rpc: EvmRpc, wallets: Sequence[str], from_block: int, to_block: int) -> list[Transfer]:
    """Token transfers to or from any of the wallets, in chain order."""
    topics = [topic_from_address(wallet) for wallet in wallets]
    size = len(topics)
    while True:
        groups = [topics[i : i + size] for i in range(0, len(topics), max(1, size))]
        filters = [f for group in groups for f in ([TOPIC_TRANSFER, None, group], [TOPIC_TRANSFER, group])]
        try:
            found = await asyncio.gather(
                *(rpc.get_logs(from_block=from_block, to_block=to_block, topics=f) for f in filters)
            )
        except FilterTooLarge:
            if size <= 1:
                raise
            size = max(1, size // 2)
            continue
        unique = {(t.tx_hash, t.log_index): t for logs in found for t in parse_transfers(logs)}
        return sorted(unique.values(), key=lambda t: (t.block, t.log_index))


# -- one transaction -----------------------------------------------------------------


@dataclass(slots=True)
class _Leg:
    """What the pools of one token exchanged in a transaction (positive: received)."""

    tokens: int = 0
    coins: float = 0.0


class TradeReader:
    """What a transaction meant to each of the wallets, from its receipt."""

    def __init__(self, book: PoolBook, money: Money, wallets: set[str]) -> None:
        self._book = book
        self._money = money
        self._wallets = wallets

    def needs_value(self, receipt: dict[str, Any]) -> bool:
        """Tokens bought outside any known pool: only the native coins sent with
        the transaction, which a receipt doesn't mention, tell their price."""
        logs = receipt.get("logs") or []
        if self._launches(receipt):
            return False
        legs = self._legs(receipt, 0)
        sender = _sender(receipt)
        if sender not in self._wallets:
            return False
        changes = self._changes(parse_transfers(logs), sender)
        return any(amount > 0 and token not in legs for token, amount in changes.items())

    def read(self, receipt: dict[str, Any], value: int, timestamp: int) -> tuple[list[Trade], list[Movement]]:
        transfers = parse_transfers(receipt.get("logs") or [])
        legs = self._legs(receipt, timestamp)
        trades: list[Trade] = []
        movements: list[Movement] = []
        involved = {a for t in transfers for a in (t.sender, t.recipient)} & self._wallets
        for wallet in sorted(involved):
            changes = self._changes(transfers, wallet)
            money_change = self._money_change(transfers, wallet, timestamp)
            acted = _sender(receipt) == wallet or money_change < 0 or _operated_by(receipt, wallet)
            spent = max(0.0, -money_change) + (value / ONE_COIN if _sender(receipt) == wallet else 0.0)
            outside_pools = sum(amount > 0 and token not in legs for token, amount in changes.items())
            tx, block = receipt["transactionHash"], int(receipt["blockNumber"], 16)
            stranger = "" if acted else _sender(receipt)
            for token, amount in changes.items():
                leg = legs.get(token)

                def trade(
                    coins: float | None,
                    amount: int = amount,
                    token: str = token,
                    wallet: str = wallet,
                    tx: str = tx,
                    block: int = block,
                    buyer: str = stranger if amount > 0 else "",
                ) -> None:
                    trades.append(Trade(wallet, token, amount > 0, abs(amount), coins, timestamp, tx, buyer, block))

                if leg and leg.tokens < 0 < amount and leg.coins > 0:
                    trade(leg.coins * min(1.0, amount / -leg.tokens))
                elif leg and amount < 0 < leg.tokens and leg.coins < 0:
                    trade(-leg.coins * min(1.0, -amount / leg.tokens))
                elif leg is None and amount > 0 and spent > 0 and not self._launches(receipt):
                    trade(spent / outside_pools)
                elif leg is None and amount < 0 < money_change:
                    trade(money_change)
                elif leg is None and amount < 0 and _sender(receipt) == wallet and _callee(receipt) != token:
                    trade(None)
                else:
                    movements.append(Movement(wallet, _other_end(transfers, wallet, token), token, amount, timestamp, tx))
        return trades, movements

    def _launches(self, receipt: dict[str, Any]) -> bool:
        """A token's creator receives its supply in the transaction that opens its pool."""
        return not receipt.get("to") or any(
            (log.get("topics") or [""])[0] in POOL_CREATION_TOPICS for log in receipt.get("logs") or []
        )

    def _changes(self, transfers: Iterable[Transfer], wallet: str) -> dict[str, int]:
        changes: Counter[str] = Counter()
        for t in transfers:
            if self._money.is_money(t.token) or t.token in self._book.emitters:
                continue
            if t.recipient == wallet:
                changes[t.token] += t.amount
            if t.sender == wallet:
                changes[t.token] -= t.amount
        return {token: amount for token, amount in changes.items() if amount}

    def _money_change(self, transfers: Iterable[Transfer], wallet: str, timestamp: int) -> float:
        total = 0.0
        for t in transfers:
            if wallet in (t.sender, t.recipient) and self._money.is_money(t.token):
                worth = self._money.value(t.token, t.amount, timestamp) or 0.0
                total += worth * ((t.recipient == wallet) - (t.sender == wallet))
        return total

    def _legs(self, receipt: dict[str, Any], timestamp: int) -> dict[str, _Leg]:
        legs: dict[str, _Leg] = {}
        for swap in parse_swaps(receipt.get("logs") or []):
            pool = self._book.pools.get(swap.pool)
            if pool is None:
                continue
            sides = ((pool.token0, swap.amount0, swap.amount1), (pool.token1, swap.amount1, swap.amount0))
            for token, amount, quote_amount in sides:
                if self._money.is_money(token):
                    continue
                coins = self._money.paid(pool.other(token), abs(quote_amount), timestamp)
                if coins is None:
                    continue
                leg = legs.setdefault(token, _Leg())
                leg.tokens += amount
                leg.coins += coins if quote_amount > 0 else -coins
        return legs


def _sender(receipt: dict[str, Any]) -> str:
    return (receipt.get("from") or "").lower()


def _callee(receipt: dict[str, Any]) -> str:
    return (receipt.get("to") or "").lower()


def _operated_by(receipt: dict[str, Any], wallet: str) -> bool:
    """A smart account acting through a relayer (ERC-4337)."""
    account = topic_from_address(wallet)
    return any(
        len(log.get("topics") or ()) > 2 and log["topics"][0] == TOPIC_USER_OPERATION and log["topics"][2] == account
        for log in receipt.get("logs") or []
    )


def _other_end(transfers: list[Transfer], wallet: str, token: str) -> str:
    for t in transfers:
        if t.token == token and wallet in (t.sender, t.recipient):
            return t.sender if t.recipient == wallet else t.recipient
    return ""


def _set_baits_apart(record: WalletRecord) -> None:
    """Buying a token "to" a well-known wallet is a trap for those who copy it.
    Unless that is how the wallet always buys (trading bots and relayers send
    the transaction for their users), such purchases aren't its own."""
    for_it = [t for t in record.trades if t.buyer]
    by_itself = sum(t.is_buy and not t.buyer for t in record.trades)
    sold = {t.token for t in record.trades if not t.is_buy}
    if len(for_it) >= _USUAL_SERVICE and len(for_it) > by_itself and any(t.token in sold for t in for_it):
        record.through_service = True
        return
    record.trades = [t for t in record.trades if not t.buyer]
    record.movements += [Movement(t.wallet, t.buyer, t.token, t.amount, t.timestamp, t.tx_hash) for t in for_it]


# -- positions -------------------------------------------------------------------------


def _positions(
    record: WalletRecord, money: Money, tape: Tape, dead_after: int, worthless: Collection[str]
) -> list[Position]:
    positions: dict[str, Position] = {}
    for trade in record.trades:
        position = positions.get(trade.token)
        if position is None:
            position = positions[trade.token] = Position(trade.token, first_trade=trade.timestamp)
        position.last_trade = trade.timestamp
        if trade.coins is None:
            position.certain = False
        if trade.is_buy:
            position.buys += 1
            position.bought += trade.amount
            position.cost += trade.coins or 0.0
        else:
            position.sold += trade.amount
            position.proceeds += trade.coins or 0.0
    moved: Counter[str] = Counter()
    for movement in record.movements:
        moved[movement.token] += abs(movement.amount)
    for token, position in positions.items():
        tolerance = _LOOSE_CHANGE * position.bought
        if position.sold > position.bought + tolerance or moved[token] > tolerance:
            position.certain = False
        remaining = position.bought - position.sold
        if remaining > tolerance:
            worth = 0.0 if token in worthless else _resale_value(money, tape, token, remaining, dead_after)
            if worth is None:
                position.certain = False
            else:
                position.open_value = worth
    return sorted(positions.values(), key=lambda p: p.first_trade)


def _resale_value(money: Money, tape: Tape, token: str, amount: int, dead_after: int) -> float | None:
    """What still-held tokens could fetch: the last price, but never more than a
    share of what the market traded lately. None when the tape never saw it."""
    series = money.series.get(token)
    if series is None:
        return None
    now = tape.end.timestamp
    if series.times[-1] < now - dead_after:
        return 0.0
    traded = series.traded_since(now - DAY) / max(tape.coverage, 1e-9)
    return min(amount * series.prices[-1] / ONE_COIN, _ABSORBABLE * traded)
