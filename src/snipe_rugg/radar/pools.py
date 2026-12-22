"""Which two tokens does a pool trade?

V2 and V3 pools answer the question themselves. A Uniswap V4 pool is only a
32-byte id inside one shared contract, and its swap event names no token; but
the same transaction moves exactly the swapped amounts in and out of that
contract, so one receipt gives the pair away, on any chain, without knowing any
periphery address. Routes through several V4 pools need care: what one pool pays
out and the next takes in never moves at all, so such a token can only be named
once one of the two pools is known from elsewhere.
"""
from __future__ import annotations

import itertools
import time
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from snipe_rugg.evm.abi import SEL_TOKEN0, SEL_TOKEN1, ZERO_ADDRESS, address_from_word
from snipe_rugg.evm.decode import Swap, Transfer, parse_swaps, parse_transfers
from snipe_rugg.evm.rpc import EvmRpc

_V4_ATTEMPTS = 3
_MAX_V4_LOOKUPS = 400
_V4_AT_ONCE = 100
_V4_SECONDS = 25.0
"""Slow nodes answer a few receipts per second: past this, the less traded pools stay unknown."""


@dataclass(slots=True, frozen=True)
class Pool:
    id: str
    emitter: str
    """The contract holding the tokens and emitting the events (the pool itself, except in V4)."""
    token0: str
    token1: str

    @property
    def is_v4(self) -> bool:
        return self.id != self.emitter

    def other(self, token: str) -> str:
        return self.token1 if token == self.token0 else self.token0


def _pair_of_v4_swap(
    swap: Swap, transfers: Iterable[Transfer], others: Sequence[Swap], pools: Mapping[str, Pool]
) -> tuple[str, str] | None:
    """`others`: the rest of the transaction's swaps in the same shared contract."""
    through = [t for t in transfers if swap.emitter in (t.sender, t.recipient)]

    def currency(amount: int) -> str | None:
        """The token that crossed the shared contract in exactly this amount and
        direction, or that another swap of the route handed over."""
        moved = {t.token for t in through if t.amount == abs(amount) and (t.recipient == swap.emitter) == (amount > 0)}
        if moved:
            return moved.pop() if len(moved) == 1 else None
        for other in others:
            known = pools.get(other.pool)
            if known and -amount in (other.amount0, other.amount1):
                return known.token0 if other.amount0 == -amount else known.token1
        return None

    token0, token1 = currency(swap.amount0), currency(swap.amount1)
    if token1 is None:
        return None
    if token0 is not None:
        return (token0, token1) if int(token0, 16) < int(token1, 16) else None
    # Native coins move without a transfer event, and always sort first. That is the
    # explanation only when there was no other swap to pass the money on to.
    if not others and {t.token for t in through} == {token1}:
        return ZERO_ADDRESS, token1
    return None


class PoolBook:
    """Every pool met so far, with its pair. Shared by all the steps of a scan."""

    def __init__(self, rpc: EvmRpc) -> None:
        self._rpc = rpc
        self.pools: dict[str, Pool] = {}
        self._by_token: dict[str, list[Pool]] = defaultdict(list)
        self._not_pools: set[str] = set()

    def of_token(self, token: str) -> list[Pool]:
        return list(self._by_token.get(token, ()))

    @property
    def emitters(self) -> set[str]:
        return {pool.emitter for pool in self.pools.values()}

    def _add(self, swap: Swap, token0: str, token1: str) -> None:
        if token0 == token1 or swap.pool in self.pools:
            return
        pool = Pool(swap.pool, swap.emitter, token0, token1)
        self.pools[pool.id] = pool
        self._by_token[token0].append(pool)
        self._by_token[token1].append(pool)

    def _unknown(self, swaps: Iterable[Swap]) -> dict[str, list[Swap]]:
        grouped: dict[str, list[Swap]] = defaultdict(list)
        for swap in swaps:
            if swap.pool not in self.pools and swap.pool not in self._not_pools:
                grouped[swap.pool].append(swap)
        return grouped

    async def learn_from_swaps(self, swaps: Iterable[Swap], *, min_swaps: int = 1) -> None:
        """`min_swaps`: ignore V4 pools traded less than that. Each one costs a
        receipt, and small chains have thousands nobody ever trades again."""
        unknown = self._unknown(swaps)
        await self._ask_contracts([group[0] for group in unknown.values() if not group[0].is_v4])
        v4 = {pool: group for pool, group in unknown.items() if group[0].is_v4}
        activity = Counter({pool: len(group) for pool, group in v4.items() if len(group) >= min_swaps})
        busiest = [pool for pool, _ in activity.most_common(_MAX_V4_LOOKUPS)]
        started = time.monotonic()
        for chunk in itertools.batched(busiest, _V4_AT_ONCE):
            await self._look_up_v4({pool: _examples(v4[pool]) for pool in chunk})
            if time.monotonic() - started >= _V4_SECONDS:
                break

    async def _look_up_v4(self, examples: dict[str, list[Swap]]) -> None:
        receipts: dict[str, dict[str, Any]] = {}
        for attempt in range(_V4_ATTEMPTS):
            wanted = {p: ex[attempt] for p, ex in examples.items() if attempt < len(ex) and p not in self.pools}
            if not wanted:
                return
            receipts |= await self._rpc.get_receipts([swap.tx_hash for swap in wanted.values()])
            self._read_v4(receipts, set(examples))

    async def learn_from_receipts(self, receipts: Mapping[str, dict[str, Any]]) -> None:
        """Learn every pool traded in these receipts; V4 needs nothing more."""
        found = [swap for receipt in receipts.values() for swap in parse_swaps(receipt.get("logs") or [])]
        unknown = self._unknown(found)
        self._read_v4(receipts, {pool for pool, group in unknown.items() if group[0].is_v4})
        await self._ask_contracts([group[0] for group in unknown.values() if not group[0].is_v4])

    def _read_v4(self, receipts: Mapping[str, dict[str, Any]], wanted: set[str]) -> None:
        wanted = wanted - self.pools.keys()
        if not wanted:
            return
        useful = []
        for receipt in receipts.values():
            logs = receipt.get("logs") or []
            swaps = [swap for swap in parse_swaps(logs) if swap.is_v4]
            if any(swap.pool in wanted for swap in swaps):
                useful.append((swaps, parse_transfers(logs)))
        # Each pool learned may name the missing token of another one's route.
        progress = True
        while progress:
            progress = False
            for swaps, transfers in useful:
                for swap in swaps:
                    if swap.pool not in wanted or swap.pool in self.pools:
                        continue
                    others = [other for other in swaps if other is not swap and other.emitter == swap.emitter]
                    pair = _pair_of_v4_swap(swap, transfers, others, self.pools)
                    if pair:
                        self._add(swap, *pair)
                        progress = True

    async def _ask_contracts(self, swaps: list[Swap]) -> None:
        if not swaps:
            return
        answers = await self._rpc.multicall([(s.pool, sel) for s in swaps for sel in (SEL_TOKEN0, SEL_TOKEN1)])
        for index, swap in enumerate(swaps):
            token0, token1 = answers[index * 2], answers[index * 2 + 1]
            if token0 and token1 and len(token0) >= 66 and len(token1) >= 66:
                self._add(swap, address_from_word(token0), address_from_word(token1))
            else:
                self._not_pools.add(swap.pool)


def _examples(swaps: list[Swap]) -> list[Swap]:
    """Trades to try in turn, from different transactions: the largest is rarely
    dust, a middling one is rarely part of a complex route."""
    by_size = sorted({s.tx_hash: s for s in swaps}.values(), key=lambda s: abs(s.amount0), reverse=True)
    picks = [by_size[0], by_size[len(by_size) // 2], by_size[-1]]
    return list({s.tx_hash: s for s in picks}.values())
