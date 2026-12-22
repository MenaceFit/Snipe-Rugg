"""Who bought a token early, and what did they pay?

Two event streams answer it: the token's transfers say who ended up with the
tokens, the pools' swaps say what was paid, and a transaction hash joins them.
Launchpads that sell from their own bonding curve emit no known swap event; for
those, what the transaction itself paid is the price. Anything received without
paying is kept apart: it is never a purchase, but free tokens straight from the
creator are exactly what an insider looks like.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any

from snipe_rugg.evm.abi import (
    BURN_ADDRESSES,
    SWAP_TOPICS,
    TOPIC_SWAP_V4,
    TOPIC_TRANSFER,
)
from snipe_rugg.evm.decode import Swap, Transfer, parse_swaps, parse_transfers
from snipe_rugg.evm.rpc import EvmRpc
from snipe_rugg.radar.money import ONE_COIN, Money
from snipe_rugg.radar.pools import Pool, PoolBook

_FIRST_SLICE = 0.1
_MIN_SOURCE_RECIPIENTS = 3
_MAX_SOURCES = 5
_MAX_CURVE_TRANSACTIONS = 600
_TAX_APPEARANCES = 5


@dataclass(slots=True, frozen=True)
class Buy:
    wallet: str
    token: str
    block: int
    timestamp: int
    tx_hash: str
    amount: int
    cost: float
    """Whole native coins, measured at the pool: router fees and gas excluded."""
    shared_by: int = 1
    """Wallets served by the same transaction."""
    on_curve: bool = False

    @property
    def price(self) -> float:
        """Raw native units per raw token unit."""
        return self.cost * ONE_COIN / self.amount


@dataclass(slots=True, frozen=True)
class Gift:
    """Tokens received without any visible payment."""

    wallet: str
    sender: str
    amount: int
    block: int
    tx_hash: str


@dataclass(slots=True)
class EarlyTrading:
    token: str
    from_block: int
    to_block: int
    buys: list[Buy] = field(default_factory=list)
    gifts: list[Gift] = field(default_factory=list)
    sellers: set[str] = field(default_factory=set)
    prices: list[tuple[int, float]] = field(default_factory=list)
    """(block, raw native units per raw token unit), in trading order."""
    volume: float = 0.0
    """Coins traded, purchases and sales together."""
    first_transfer: Transfer | None = None


@dataclass(slots=True)
class _Transaction:
    block: int
    order: int
    timestamp: int
    transfers: list[Transfer] = field(default_factory=list)
    tokens_in: int = 0  # what the pools received (negative: a purchase)
    coins_in: float = 0.0
    traded: bool = False


async def read_early_trading(
    rpc: EvmRpc,
    book: PoolBook,
    money: Money,
    token: str,
    *,
    from_block: int,
    to_block: int,
    time_of: Callable[[int], int],
    max_transfers: int = 20_000,
) -> EarlyTrading:
    transfers, to_block = await _first_transfers(rpc, token, from_block, to_block, max_transfers)
    result = EarlyTrading(token, from_block, to_block)
    if not transfers:
        return result
    result.first_transfer = transfers[0]
    transactions = _group(transfers, time_of)
    pools = book.of_token(token)
    _add_swaps(transactions, token, book, money, await swaps_of(rpc, pools, from_block, to_block), time_of, result)

    sources = _unexplained_sources(transactions, book.emitters)
    examples = await _examine(rpc, sources)
    await book.learn_from_receipts(examples.receipts)
    discovered = [pool for pool in book.of_token(token) if pool not in pools]
    if discovered:
        swaps = await swaps_of(rpc, discovered, from_block, to_block)
        _add_swaps(transactions, token, book, money, swaps, time_of, result)
        sources = _unexplained_sources(transactions, book.emitters)
    payments = await _curve_payments(rpc, money, transactions, sources, examples)

    ignored = {token, *BURN_ADDRESSES, *book.emitters, *(s for s in sources if examples.sells_from(s, money))}
    _settle(transactions, token, payments, ignored, result)
    result.prices.sort()
    return result


async def read_prices(
    rpc: EvmRpc,
    book: PoolBook,
    money: Money,
    token: str,
    *,
    from_block: int,
    to_block: int,
    time_of: Callable[[int], int],
) -> list[tuple[int, float]]:
    """(block, price) of every trade in the pools known so far."""
    result = EarlyTrading(token, from_block, to_block)
    _add_swaps({}, token, book, money, await swaps_of(rpc, book.of_token(token), from_block, to_block), time_of, result)
    return sorted(result.prices)


# -- reading the chain ---------------------------------------------------------


async def _first_transfers(
    rpc: EvmRpc, token: str, from_block: int, to_block: int, wanted: int
) -> tuple[list[Transfer], int]:
    """The transfers from `from_block` on, up to about `wanted` of them, and the
    block they really go up to. A first slice tells how far the budget reaches."""
    middle = min(to_block, from_block + max(1, int((to_block - from_block + 1) * _FIRST_SLICE)) - 1)
    found = await transfers_of(rpc, token, from_block, middle)
    if middle >= to_block or len(found) >= wanted:
        return found, middle
    density = len(found) / (middle - from_block + 1)
    reach = to_block if density == 0 else min(to_block, middle + int((wanted - len(found)) / density * 1.3))
    return found + await transfers_of(rpc, token, middle + 1, reach), reach


async def transfers_of(rpc: EvmRpc, token: str, from_block: int, to_block: int) -> list[Transfer]:
    return parse_transfers(
        await rpc.get_logs(from_block=from_block, to_block=to_block, address=token, topics=[TOPIC_TRANSFER])
    )


async def swaps_of(rpc: EvmRpc, pools: Iterable[Pool], from_block: int, to_block: int) -> list[Swap]:
    contracts = [pool.id for pool in pools if not pool.is_v4]
    shared: dict[str, list[str]] = defaultdict(list)
    for pool in pools:
        if pool.is_v4:
            shared[pool.emitter].append(pool.id)
    logs: list[dict[str, Any]] = []
    if contracts:
        logs += await rpc.get_logs(
            from_block=from_block, to_block=to_block, address=contracts, topics=[list(SWAP_TOPICS)]
        )
    for emitter, ids in shared.items():
        logs += await rpc.get_logs(
            from_block=from_block, to_block=to_block, address=emitter, topics=[TOPIC_SWAP_V4, ids]
        )
    return parse_swaps(logs)


@dataclass(slots=True)
class _Examples:
    """A few transactions per unexplained source of tokens, looked at in full."""

    by_source: dict[str, list[str]]
    receipts: dict[str, dict[str, Any]]
    transactions: dict[str, dict[str, Any]]

    def paid_in_coins(self, source: str) -> bool:
        return any(int(self.transactions.get(tx, {}).get("value") or "0x0", 16) > 0 for tx in self.by_source.get(source, ()))

    def paid_in_tokens(self, source: str, money: Money) -> bool:
        return any(_money_sent(self.receipts[tx], money, 0) > 0 for tx in self.by_source.get(source, ()) if tx in self.receipts)

    def sells_from(self, source: str, money: Money) -> bool:
        return self.paid_in_coins(source) or self.paid_in_tokens(source, money)


async def _examine(rpc: EvmRpc, sources: dict[str, list[str]]) -> _Examples:
    picks = {
        source: list(dict.fromkeys((txs[0], txs[len(txs) // 2], txs[-1]))) for source, txs in sources.items()
    }
    hashes = [tx for txs in picks.values() for tx in txs]
    if not hashes:
        return _Examples({}, {}, {})
    return _Examples(picks, await rpc.get_receipts(hashes), await rpc.get_transactions(hashes))


async def _curve_payments(
    rpc: EvmRpc,
    money: Money,
    transactions: dict[str, _Transaction],
    sources: dict[str, list[str]],
    examples: _Examples,
) -> dict[str, float]:
    """What each transaction buying from a bonding curve paid, in native coins."""
    paid: dict[str, float] = {}
    in_coins = [tx for source, txs in sources.items() if examples.paid_in_coins(source) for tx in txs]
    found = await rpc.get_transactions(in_coins[:_MAX_CURVE_TRANSACTIONS]) if in_coins else {}
    for tx, body in found.items():
        paid[tx] = int(body.get("value") or "0x0", 16) / ONE_COIN
    in_tokens = [
        tx
        for source, txs in sources.items()
        if not examples.paid_in_coins(source) and examples.paid_in_tokens(source, money)
        for tx in txs
    ]
    receipts = await rpc.get_receipts(in_tokens[:_MAX_CURVE_TRANSACTIONS]) if in_tokens else {}
    for tx, receipt in receipts.items():
        paid[tx] = _money_sent(receipt, money, transactions[tx].timestamp)
    return {tx: amount for tx, amount in paid.items() if amount > 0}


def _money_sent(receipt: dict[str, Any], money: Money, timestamp: int) -> float:
    """Dollars or wrapped coins that left the transaction's sender, in native coins."""
    sender = (receipt.get("from") or "").lower()
    total = 0.0
    for transfer in parse_transfers(receipt.get("logs") or []):
        if transfer.sender == sender and money.is_money(transfer.token):
            total += money.value(transfer.token, transfer.amount, timestamp) or 0.0
    return total


# -- making sense of it ----------------------------------------------------------


def _group(transfers: list[Transfer], time_of: Callable[[int], int]) -> dict[str, _Transaction]:
    transactions: dict[str, _Transaction] = {}
    for t in transfers:
        known = transactions.get(t.tx_hash)
        if known is None:
            known = transactions[t.tx_hash] = _Transaction(t.block, t.log_index, t.timestamp or time_of(t.block))
        known.transfers.append(t)
    return transactions


def _add_swaps(
    transactions: dict[str, _Transaction],
    token: str,
    book: PoolBook,
    money: Money,
    swaps: list[Swap],
    time_of: Callable[[int], int],
    result: EarlyTrading,
) -> None:
    for swap in swaps:
        pool = book.pools[swap.pool]
        is_first = token == pool.token0
        amount, quote_amount = (swap.amount0, swap.amount1) if is_first else (swap.amount1, swap.amount0)
        timestamp = swap.timestamp or time_of(swap.block)
        quote_price = money.raw_price(pool.other(token), timestamp)
        coins = money.paid(pool.other(token), abs(quote_amount), timestamp)
        spot = swap.price_1_per_0
        if quote_price is None or coins is None or not spot:
            continue
        result.prices.append((swap.block, (spot if is_first else 1 / spot) * quote_price))
        result.volume += coins
        known = transactions.get(swap.tx_hash)
        if known is not None:
            known.traded = True
            known.tokens_in += amount
            known.coins_in += coins if quote_amount > 0 else -coins


def _balance_changes(transaction: _Transaction) -> Counter[str]:
    changes: Counter[str] = Counter()
    for t in transaction.transfers:
        changes[t.sender] -= t.amount
        changes[t.recipient] += t.amount
    return changes


def _unexplained_sources(transactions: dict[str, _Transaction], pools: set[str]) -> dict[str, list[str]]:
    """Addresses handing tokens to several wallets with no swap we know of: an
    undiscovered pool, a bonding curve, or an airdrop."""
    recipients: dict[str, set[str]] = defaultdict(set)
    hashes: dict[str, list[str]] = defaultdict(list)
    for tx, transaction in transactions.items():
        if transaction.traded:
            continue
        for t in transaction.transfers:
            if t.recipient not in BURN_ADDRESSES and t.recipient not in pools:
                recipients[t.sender].add(t.recipient)
                if not hashes[t.sender] or hashes[t.sender][-1] != tx:
                    hashes[t.sender].append(tx)
    busy = sorted((s for s in recipients if len(recipients[s]) >= _MIN_SOURCE_RECIPIENTS), key=lambda s: -len(recipients[s]))
    return {source: hashes[source] for source in busy[:_MAX_SOURCES]}


def _settle(
    transactions: dict[str, _Transaction], token: str, payments: dict[str, float], ignored: set[str], result: EarlyTrading
) -> None:
    purchases: list[tuple[str, _Transaction, dict[str, int], int, float, bool]] = []
    for tx, transaction in transactions.items():
        changes = _balance_changes(transaction)
        gained = {a: n for a, n in changes.items() if n > 0 and a not in ignored}
        if transaction.tokens_in > 0 and transaction.coins_in < 0:
            result.sellers.update(a for a, n in changes.items() if n < 0 and a not in ignored)
        if not gained:
            continue
        if transaction.tokens_in < 0 and transaction.coins_in > 0:
            purchases.append((tx, transaction, gained, -transaction.tokens_in, transaction.coins_in, False))
        elif tx in payments:
            purchases.append((tx, transaction, gained, sum(gained.values()), payments[tx], True))
        elif not transaction.traded:
            giver = min(changes, key=lambda a: changes[a])
            result.gifts.extend(Gift(a, giver, n, transaction.block, tx) for a, n in gained.items())

    taxers = _tax_wallets(gained for _, _, gained, _, _, _ in purchases)
    for tx, transaction, gained, sold, coins, on_curve in purchases:
        buyers = {a: n for a, n in gained.items() if a not in taxers}
        for wallet, amount in buyers.items():
            cost = coins * min(1.0, amount / sold)
            buy = Buy(wallet, token, transaction.block, transaction.timestamp, tx, amount, cost, len(buyers), on_curve)
            result.buys.append(buy)
            if on_curve:
                result.prices.append((buy.block, buy.price))
                result.volume += buy.cost
    result.buys.sort(key=lambda b: (b.block, transactions[b.tx_hash].order))


def _tax_wallets(purchases: Iterable[dict[str, int]]) -> set[str]:
    """Addresses that get a small part of everybody's purchase."""
    served: dict[str, set[str]] = defaultdict(set)
    for gained in purchases:
        if len(gained) < 2:
            continue
        main = max(gained, key=lambda a: gained[a])
        for address in gained:
            if address != main:
                served[address].add(main)
    return {address for address, mains in served.items() if len(mains) >= _TAX_APPEARANCES}
