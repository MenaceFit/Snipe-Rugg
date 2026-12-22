"""Can the holders of this token get their money back out?

Each check looks for one known trick, on what the chain shows: sales that really
happened, or one simulated from a real holder; the tax people really paid; what
the contract's owner can still do; who holds the supply; how much money is in the
pool and whether it can be pulled. Finding nothing proves nothing, so the best
possible result is never "safe", only "no known trap found".
"""
from __future__ import annotations

import math
import re
import statistics
from collections import Counter, defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from enum import StrEnum

from snipe_rugg.evm.abi import (
    BEACON_SLOT,
    BURN_ADDRESSES,
    IMPLEMENTATION_SLOT,
    OWNER_POWERS,
    SEL_BALANCE_OF,
    SEL_GET_OWNER,
    SEL_OWNER,
    SEL_TOTAL_SUPPLY,
    SEL_TRANSFER,
    ZERO_ADDRESS,
    address_from_word,
    encode_address,
    encode_uint,
    to_uint,
)
from snipe_rugg.evm.blocks import BlockClock
from snipe_rugg.evm.decode import Swap, Transfer
from snipe_rugg.evm.rpc import EvmRpc, EvmRpcError
from snipe_rugg.evm.tokens import TokenInfo
from snipe_rugg.radar.early import swaps_of, transfers_of
from snipe_rugg.radar.liquidity import when_withdrawn
from snipe_rugg.radar.money import Money
from snipe_rugg.radar.pools import Pool, PoolBook

__all__ = ["Check", "Level", "Safety", "check_token"]

_HOURS_READ = (0.25, 1.0, 6.0, 24.0, 72.0)
_ENOUGH_TRANSFERS = 400
_TRANSACTIONS_FOR_POOLS = 25
_ENOUGH_SELLERS = 3
_SIMULATED_HOLDERS = 3
_SMALL_SALE = 10
"""A sale that is refused is tried again this many times smaller."""
_HOLDERS_READ = 300
_TAX_WARNING, _TAX_DANGER = 0.01, 0.25
_TOP_WARNING, _TOP_DANGER = 0.25, 0.50
_DEPTH_WARNING_USD, _DEPTH_DANGER_USD = 250.0, 50.0
_TEN_PERCENT = 1 - math.sqrt(0.9)
"""Share of a pool's money side a sale takes out when it lowers the price by 10%."""
_BURNT = 0.9
_CLONE = re.compile(r"73([0-9a-f]{40})5a?f43|73([0-9a-f]{40})5a")
_CLONE_SIZE = 120


class Level(StrEnum):
    OK = "ok"
    UNKNOWN = "unknown"
    WARNING = "warning"
    DANGER = "danger"


_SEVERITY = {Level.OK: 0, Level.UNKNOWN: 1, Level.WARNING: 2, Level.DANGER: 3}


@dataclass(slots=True, frozen=True)
class Check:
    name: str
    level: Level
    detail: str


@dataclass(slots=True)
class Safety:
    token: TokenInfo
    checks: list[Check]

    @property
    def level(self) -> Level:
        return max((check.level for check in self.checks), key=_SEVERITY.__getitem__, default=Level.UNKNOWN)

    @property
    def summary(self) -> str:
        """One line for an alert: what is wrong, or that nothing known was found."""
        for level, label in ((Level.DANGER, "DANGER"), (Level.WARNING, "Caution")):
            found = [check.detail for check in self.checks if check.level is level]
            if found:
                return f"{label}: {'; '.join(found)}"
        return "No known trap found, which is not a guarantee"


@dataclass(slots=True)
class _Market:
    """The token's latest trades, transaction by transaction."""

    buyers: list[str] = field(default_factory=list)
    """Latest last."""
    sellers: set[str] = field(default_factory=set)
    lost_buying: list[float] = field(default_factory=list)
    """Share of each purchase the buyer never received."""
    lost_selling: list[float] = field(default_factory=list)


async def check_token(rpc: EvmRpc, clock: BlockClock, book: PoolBook, money: Money, token: TokenInfo) -> Safety:
    head = await clock.head()
    transfers, from_block = await _latest_transfers(rpc, token.address, head.number, await clock.seconds_per_block())
    if not book.of_token(token.address):
        latest = list(dict.fromkeys(t.tx_hash for t in reversed(transfers)))[:_TRANSACTIONS_FOR_POOLS]
        await book.learn_from_receipts(await rpc.get_receipts(latest))
    pools = book.of_token(token.address)
    swaps = await swaps_of(rpc, pools, from_block, head.number) if pools else []
    market = _read_market(token.address, pools, transfers, swaps)
    balances = await _balances(rpc, token.address, pools, transfers)
    checks = [
        await _check_sales(rpc, token, pools, market, balances),
        _check_tax(market),
        *await _check_contract(rpc, token.address),
        await _check_holders(rpc, token, transfers, balances),
        await _check_liquidity(rpc, money, token.address, pools, swaps, head.number, head.timestamp),
        await _check_withdrawal(rpc, pools, swaps),
    ]
    return Safety(token, checks)


# -- reading ---------------------------------------------------------------------------


async def _latest_transfers(rpc: EvmRpc, token: str, head: int, spacing: float) -> tuple[list[Transfer], int]:
    """Going back in time until there is enough to judge."""
    found: list[Transfer] = []
    from_block = head + 1
    for hours in _HOURS_READ:
        since = max(1, head - int(hours * 3600 / spacing))
        if since < from_block:
            found = await transfers_of(rpc, token, since, from_block - 1) + found
            from_block = since
        if len(found) >= _ENOUGH_TRANSFERS:
            break
    return found, from_block


def _read_market(token: str, pools: Iterable[Pool], transfers: Iterable[Transfer], swaps: Iterable[Swap]) -> _Market:
    known = {pool.id: pool for pool in pools}
    emitters = {pool.emitter for pool in known.values()}
    into_pools: Counter[str] = Counter()
    for swap in swaps:
        into_pools[swap.tx_hash] += swap.amount0 if known[swap.pool].token0 == token else swap.amount1
    by_transaction: dict[str, list[Transfer]] = defaultdict(list)
    for transfer in transfers:
        by_transaction[transfer.tx_hash].append(transfer)

    market = _Market()
    for tx, group in by_transaction.items():
        changes: Counter[str] = Counter()
        for t in group:
            changes[t.sender] -= t.amount
            changes[t.recipient] += t.amount
            if t.sender == token and t.recipient in emitters:
                into_pools[tx] -= t.amount  # a tax token cashing in what it collected
        people = {a: n for a, n in changes.items() if n and a not in emitters and a not in BURN_ADDRESSES and a != token}
        if not people:
            continue
        if into_pools[tx] > 0:
            seller = min(people, key=people.__getitem__)
            if people[seller] < 0:
                market.sellers.add(seller)
                market.lost_selling.append(max(0.0, 1 - into_pools[tx] / -people[seller]))
        elif into_pools[tx] < 0:
            buyer = max(people, key=people.__getitem__)
            if people[buyer] > 0:
                market.buyers.append(buyer)
                market.lost_buying.append(max(0.0, 1 - people[buyer] / -into_pools[tx]))
    return market


async def _balances(rpc: EvmRpc, token: str, pools: Iterable[Pool], transfers: Iterable[Transfer]) -> dict[str, int]:
    """What the wallets seen lately hold now, the largest receivers first. Empty when the token won't say."""
    nobody = {token, *BURN_ADDRESSES, *(pool.emitter for pool in pools)}
    net: Counter[str] = Counter()
    for t in transfers:
        net[t.recipient] += t.amount
        net[t.sender] -= t.amount
    wallets = [address for address, _ in net.most_common(_HOLDERS_READ) if address not in nobody]
    answers = await rpc.multicall([(token, SEL_BALANCE_OF + encode_address(wallet)) for wallet in wallets])
    return {wallet: to_uint(answer[2:66]) for wallet, answer in zip(wallets, answers, strict=True) if answer and len(answer) > 2}


# -- the checks ------------------------------------------------------------------------


async def _check_sales(
    rpc: EvmRpc, token: TokenInfo, pools: Sequence[Pool], market: _Market, balances: dict[str, int]
) -> Check:
    holders = [w for w in dict.fromkeys(reversed(market.buyers)) if balances.get(w)][:_SIMULATED_HOLDERS]
    whole, part = await _simulate_sales(rpc, token.address, pools, {w: balances[w] for w in holders})
    sellers = len(market.sellers)
    if whole is False and part is False:
        cannot = "can no longer" if sellers else "cannot"
        return Check("sales", Level.DANGER, f"holders {cannot} sell: the contract refuses their transfers to the pool")
    if whole is False:
        return Check("sales", Level.WARNING, "only small amounts can be sold at a time")
    if sellers >= _ENOUGH_SELLERS:
        return Check("sales", Level.OK, f"{sellers} wallets sold it recently")
    seen = f"only {sellers} wallets sold it so far" if sellers else "nobody sold it yet"
    if whole:
        return Check("sales", Level.WARNING, f"{seen}, although a simulated sale works")
    return Check("sales", Level.UNKNOWN if not market.buyers else Level.WARNING, f"{seen}, and a sale could not be simulated")


async def _simulate_sales(
    rpc: EvmRpc, token: str, pools: Sequence[Pool], holdings: dict[str, int]
) -> tuple[bool | None, bool | None]:
    """Can holders move all they have to the pool? And a small part of it?
    None when there was nobody to ask."""
    if not pools or not holdings:
        return None, None
    target = pools[0].emitter

    async def accepted(divisor: int) -> bool:
        requests = [
            {"from": holder, "to": token, "data": SEL_TRANSFER + encode_address(target) + encode_uint(max(1, amount // divisor))}
            for holder, amount in holdings.items()
        ]
        answers = await rpc.batch([("eth_call", [request, "latest"]) for request in requests])
        # Some tokens return nothing; those that return false did not move anything.
        return any(answer is not None and (len(answer) <= 2 or to_uint(answer[2:66]) != 0) for answer in answers)

    if await accepted(1):
        return True, True
    return False, await accepted(_SMALL_SALE)


def _check_tax(market: _Market) -> Check:
    if not market.lost_buying and not market.lost_selling:
        return Check("tax", Level.UNKNOWN, "no trade to measure a tax on")
    buying = statistics.median(market.lost_buying) if market.lost_buying else 0.0
    selling = statistics.median(market.lost_selling) if market.lost_selling else 0.0
    worst = max(buying, selling)
    if worst < _TAX_WARNING:
        return Check("tax", Level.OK, "no tax on recent trades")
    level = Level.DANGER if worst >= _TAX_DANGER else Level.WARNING
    on_sales = f"{selling:.0%} on sales" if market.lost_selling else "unknown on sales"
    return Check("tax", level, f"tax of {buying:.0%} on purchases, {on_sales}")


async def _check_contract(rpc: EvmRpc, token: str) -> list[Check]:
    code = (await rpc.get_codes([token])).get(token, "").lower().removeprefix("0x")
    slots = await rpc.batch([("eth_getStorageAt", [token, slot, "latest"]) for slot in (IMPLEMENTATION_SLOT, BEACON_SLOT)])
    behind = [address_from_word(value) for value in slots if value and to_uint(value[2:]) != 0]
    if len(code) <= _CLONE_SIZE * 2 and (clone := _CLONE.search(code)):
        behind.append("0x" + next(part for part in clone.groups() if part))
    if behind:
        code += "".join((await rpc.get_codes(behind)).values()).lower()

    powers = [
        power for power, functions in OWNER_POWERS.items() if any(_has_function(code, selector) for _, selector in functions)
    ]
    answers = await rpc.multicall([(token, SEL_OWNER), (token, SEL_GET_OWNER)])
    owner = next((address_from_word(a) for a in answers if a and len(a) >= 66), None)
    listed = ", ".join(powers)
    if not code:
        control = Check("owner", Level.UNKNOWN, "its code could not be read")
    elif owner in BURN_ADDRESSES:
        control = Check("owner", Level.OK, "its owner gave up control")
    elif powers and owner:
        control = Check("owner", Level.WARNING, f"its owner can {listed}")
    elif powers:
        control = Check("owner", Level.WARNING, f"its code can {listed}, and who may do it is unknown")
    else:
        control = Check("owner", Level.OK, "no known way for an owner to harm holders")
    replaceable = any(value and to_uint(value[2:]) != 0 for value in slots)
    fixed = Check("code", Level.OK, "its code cannot be replaced") if code else Check("code", Level.UNKNOWN, "code unknown")
    return [control, Check("code", Level.WARNING, "its code can be replaced at any time") if replaceable else fixed]


def _has_function(code: str, selector: str) -> bool:
    """A contract compares the called function with each of its own: PUSH4 <selector>."""
    position = code.find("63" + selector)
    while position != -1 and position % 2:
        position = code.find("63" + selector, position + 1)
    return position != -1


async def _check_holders(
    rpc: EvmRpc, token: TokenInfo, transfers: Sequence[Transfer], balances: dict[str, int]
) -> Check:
    if not balances or not token.supply:
        return Check("holders", Level.UNKNOWN, "its holders could not be read")
    largest = sorted(balances.items(), key=lambda item: item[1], reverse=True)[:10]
    codes = await rpc.get_codes([wallet for wallet, _ in largest])
    wallets = sum(amount for wallet, amount in largest if len(codes.get(wallet, "0x")) <= 2) / token.supply
    contracts = sum(amount for wallet, amount in largest if len(codes.get(wallet, "0x")) > 2) / token.supply
    complete = any(t.sender == ZERO_ADDRESS and t.amount * 2 >= token.supply for t in transfers)
    whose = "the 10 largest wallets" if complete else "10 wallets among those seen lately"
    detail = f"{whose} hold {wallets:.0%} of the supply"
    if contracts >= 0.05:
        detail += f", contracts that may be lockers or other pools {contracts:.0%}"
    if wallets >= _TOP_DANGER:
        return Check("holders", Level.DANGER, detail)
    if wallets >= _TOP_WARNING:
        return Check("holders", Level.WARNING, detail)
    return Check("holders", Level.OK if complete else Level.UNKNOWN, detail)


async def _check_liquidity(
    rpc: EvmRpc, money: Money, token: str, pools: Sequence[Pool], swaps: Iterable[Swap], head: int, now: int
) -> Check:
    latest = {swap.pool: swap for swap in swaps}
    if not latest:
        return Check("liquidity", Level.UNKNOWN, "no recent trade to measure its liquidity on")
    traded = [pool for pool in pools if pool.id in latest]
    left = [await when_withdrawn(rpc, token, pool, latest[pool.id], head) for pool in traded]
    if all(left):
        return Check("liquidity", Level.DANGER, "its liquidity was withdrawn: nobody can sell it any more")
    traded = [pool for pool, block in zip(traded, left, strict=True) if block is None]
    answers = await rpc.multicall([(pool.other(token), SEL_BALANCE_OF + encode_address(pool.emitter)) for pool in traded])
    deepest = 0.0
    for pool, answer in zip(traded, answers, strict=True):
        held = to_uint(answer[2:66]) if answer and len(answer) > 2 else None
        depth = _depth(latest[pool.id], pool, token, held)
        deepest = max(deepest, money.value(pool.other(token), depth, now) or 0.0)
    dollars = money.usd(deepest)
    if dollars is None:
        return Check("liquidity", Level.UNKNOWN, f"selling {deepest:.3g} {money.native_symbol} lowers its price by 10%")
    sale = f"${dollars:,.0f}" if dollars >= 1 else "less than $1"
    detail = f"selling {sale} lowers its price by 10%"
    if dollars < _DEPTH_DANGER_USD:
        return Check("liquidity", Level.DANGER, detail)
    return Check("liquidity", Level.WARNING if dollars < _DEPTH_WARNING_USD else Level.OK, detail)


def _depth(swap: Swap, pool: Pool, token: str, held: int | None) -> float:
    """Raw units of the other token to take out of the pool to lower the price by 10%."""
    if not swap.sqrt_price_x96 or swap.liquidity is None:
        return (held or 0) * _TEN_PERCENT
    root = swap.sqrt_price_x96 / 2**96
    money_side = swap.liquidity * root if token == pool.token0 else swap.liquidity / root
    depth = money_side * _TEN_PERCENT
    # A V4 pool's money is mixed with every other pool's: its own share isn't known.
    return depth if pool.is_v4 or held is None else min(depth, float(held))


async def _check_withdrawal(rpc: EvmRpc, pools: Sequence[Pool], swaps: Iterable[Swap]) -> Check:
    """Only old-style (V2) pools say who owns their liquidity in a way any chain shares."""
    shared = Counter(swap.pool for swap in swaps if swap.sqrt_price_x96 is None and not swap.is_v4)
    if not pools or not shared:
        return Check("withdrawal", Level.UNKNOWN, "whether its liquidity can be withdrawn was not checked")
    pool = shared.most_common(1)[0][0]
    burnt = sorted(BURN_ADDRESSES)
    try:
        supply, *owned = await rpc.multicall(
            [(pool, SEL_TOTAL_SUPPLY), *((pool, SEL_BALANCE_OF + encode_address(address)) for address in burnt)]
        )
    except EvmRpcError:
        supply, owned = None, []
    total = to_uint(supply[2:66]) if supply and len(supply) > 2 else 0
    if not total:
        return Check("withdrawal", Level.UNKNOWN, "whether its liquidity can be withdrawn could not be read")
    share = sum(to_uint(a[2:66]) for a in owned if a and len(a) > 2) / total
    if share >= _BURNT:
        return Check("withdrawal", Level.OK, f"{share:.0%} of its liquidity is burnt")
    return Check("withdrawal", Level.WARNING, "whoever provided its liquidity may withdraw it")
