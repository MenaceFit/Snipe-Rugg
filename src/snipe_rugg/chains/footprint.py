"""Where has a wallet been?

The same key controls the same address on every EVM chain, so asking each chain
how many transactions an address sent there shows everywhere its owner trades.
Good wallets showing up on a chain nobody talks about yet is the earliest sign
that something is starting on it, and it needs no indexer: two small calls per
wallet and chain, grouped in batches.
"""
from __future__ import annotations

import asyncio
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field

from snipe_rugg.chains.models import Chain
from snipe_rugg.chains.network import Network
from snipe_rugg.evm.rpc import EvmRpcError

_ONE_COIN = 10**18
_DUST = 10**14
"""Airdropped fractions of a cent aren't a presence."""


@dataclass(slots=True, frozen=True)
class Presence:
    chain: Chain
    transactions: int
    """Sent by the wallet on that chain. 0: coins arrived, nothing done with them yet."""
    balance: float
    """In native coins."""


@dataclass(slots=True)
class Footprint:
    presences: dict[str, list[Presence]] = field(default_factory=dict)
    unreachable: list[Chain] = field(default_factory=list)
    """Chains that didn't answer: nothing can be said about them."""

    def of(self, wallet: str) -> list[Presence]:
        """Most active chain first."""
        return self.presences.get(wallet.lower(), [])


async def find_footprint(
    network: Network,
    chains: Iterable[Chain],
    wallets: Sequence[str],
    *,
    seconds_per_chain: float = 15.0,
    concurrency: int = 40,
) -> Footprint:
    wallets = list(dict.fromkeys(wallet.lower() for wallet in wallets))
    footprint = Footprint({wallet: [] for wallet in wallets})
    gate = asyncio.Semaphore(concurrency)

    async def look_on(chain: Chain) -> None:
        async with gate:
            calls = [(m, [w, "latest"]) for w in wallets for m in ("eth_getTransactionCount", "eth_getBalance")]
            try:
                async with network.visit(chain) as rpc, asyncio.timeout(seconds_per_chain):
                    answers = await rpc.batch(calls)
            except (EvmRpcError, TimeoutError):
                answers = [None]
            if None in answers:
                footprint.unreachable.append(chain)
                return
            for wallet, nonce, balance in zip(wallets, answers[::2], answers[1::2], strict=True):
                transactions, held = int(nonce, 16), int(balance, 16)
                if transactions or held >= _DUST:
                    footprint.presences[wallet].append(Presence(chain, transactions, held / _ONE_COIN))

    await asyncio.gather(*(look_on(chain) for chain in chains))
    for presences in footprint.presences.values():
        presences.sort(key=lambda p: (p.transactions, p.balance), reverse=True)
    return footprint
